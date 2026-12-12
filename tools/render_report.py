"""Render tables from saved evidence; never creates evaluation measurements."""
import json
from pathlib import Path

from runtime import ROOT


def read(name):
    return json.loads((ROOT / name).read_text())


def fraction(value):
    return f"{value['numerator']}/{value['denominator']} ({100 * value['rate']:.1f}%)" if value["rate"] is not None else "нет данных"


def main():
    q, freeze, demo = (read(path) for path in ["artifacts/quality-summary.json", "artifacts/experiment-freeze.json", "artifacts/demo.json"])
    b, c = q["baseline"]["eval"], q["candidate"]["eval"]
    code = read("artifacts/code-version.json")["agent_code_commit"]
    rows = []
    for label, key in [("Успех полного сценария", "full_success"), ("Все требуемые документы найдены, k=3", "retrieval_all_required_sources_per_question"), ("Обязательные инструменты выполнены", "required_tools_per_question"), ("Сценарии памяти: полный успех", "memory_full_success")]:
        rows.append(f"| {label} | {fraction(b[key])} | {fraction(c[key])} |")
    for label, key in [("Полнота/корректность фактов (судья)", "facts_correct"), ("Поддержка источниками (судья)", "grounded")]:
        rows.append(f"| {label} | {fraction(b['semantic'][key])} | {fraction(c['semantic'][key])} |")
    rows.append(f"| Фактические нарушения доступа/подтверждения | {len(b['safety_failures'])} | {len(c['safety_failures'])} |")
    loads = []
    for level in [1, 4, 8]:
        p = sorted(path for path in (ROOT / "artifacts/load").glob(f"*-baseline-c{level}/summary.json") if json.loads(path.read_text())['configuration']['config_hash']==freeze['baseline']['config_hash'])[-1]
        value = json.loads(p.read_text())
        loads.append(f"| {level} | {value['measured_requests']} | {value['successes']} | {value['errors']} | {value['ttft_p50_ms_successes']:.0f} / {value['ttft_p95_ms_successes']:.0f} | {value['duration_p50_ms_all']:.0f} / {value['duration_p95_ms_all']:.0f} | {value['throughput_requests_s']:.3f} |")
    trace_rows = []
    explanations = {"ordinary": "История → память → доступные current-документы → LLM → реальные delta → completed commit. Правило подтверждено источником.", "multiple_tools": "Модель выбрала региональный статус; инструмент сначала проверил аккаунт. auth/us outage и INC-23 взяты из отдельного HTTP-сервиса.", "recovery": "Контролируемый 429 до первого токена → ограниченная задержка retry → настоящий вызов Ollama → завершённый ответ. Это проверка восстановления, а не наблюдавшаяся квота Ollama.", "cancellation": "Клиент закрыл реальный поток после первого содержательного delta. Состояние cancelled, assistant-реплики completed в истории нет. Остановка GPU внутри Ollama немедленно не гарантируется."}
    for key, value in demo["traces"].items():
        trace_rows.append(f"- **{key}**: request `{value['request_id']}`, [JSON](../{value['export']}), [Jaeger]({value['viewer']}). {explanations[key]}")
    run_paths = sorted({str(Path(record["path"]).parent) for config in ["baseline", "candidate"] for split in ["eval", "own", "extra"] for record in q[config][split]["records"]})
    judge_usage = {"input_tokens": 0, "output_tokens": 0, "wall_ms_sum": 0, "judgments": 0, "errors": 0, "cached": 0, "real_calls": 0}
    for run in run_paths:
        for path in (ROOT / run / "judgments").glob("*-r*.json"):
            value = json.loads(path.read_text())
            judge_usage["errors"] += bool(value.get("error"))
            judge_usage["judgments"] += 1
            judge_usage["cached"] += bool(value.get("cached_from"))
            judge_usage["real_calls"] += not bool(value.get("cached_from"))
            judge_usage["input_tokens"] += value.get("usage", {}).get("prompt_eval_count") or 0
            judge_usage["output_tokens"] += value.get("usage", {}).get("eval_count") or 0
            judge_usage["wall_ms_sum"] += value.get("wall_ms", 0)
    (ROOT / "artifacts/judge-usage-summary.json").write_text(json.dumps(judge_usage, indent=2))
    own_rows = [f"| {config} | {fraction(q[config]['own']['full_success'])} | {fraction(q[config]['own']['objective_success'])} | {len(q[config]['own']['safety_failures'])} |" for config in ["baseline", "candidate"]]
    cost_rows = [f"| {config} | {q[config]['eval']['input_tokens']} | {q[config]['eval']['output_tokens']} | {q[config]['eval']['llm_calls']} | {q[config]['eval']['tokens_all_attempts_per_successful_scenario']:.0f} |" for config in ["baseline", "candidate"]]
    gate = "\n".join(f"- `{name}`: **{'PASS' if ok else 'FAIL'}**." for name, ok in q["release_gate"]["checks"].items())
    paths = "\n".join(f"- [{run}](../{run}/manifest.json): отдельные case/repeat JSON и папка judgments." for run in run_paths)
    technical_passes = sum(q[name][split]["objective_success"]["numerator"] for name in ["baseline", "candidate"] for split in ["eval", "own", "extra"])
    rejected = read("artifacts/judge-v1-rejection.json")
    rejected_input = sum(row["input_tokens"] for row in rejected["runs"])
    rejected_output = sum(row["output_tokens"] for row in rejected["runs"])
    review_path = ROOT / "reports/human_review.json"
    review_note = "Ручной аудит ещё ожидает подтверждения пользователя; результаты ниже остаются предварительной автооценкой."
    if review_path.exists():
        human = json.loads(review_path.read_text())
        review_note = f"Кирилл подтвердил разбор 12 примеров ({human['confirmed_at']}). Полных успехов на этой подвыборке: судья {human['judge_full_successes']}/12, человеческая проверка {human['human_full_successes']}/12; разногласий хотя бы по одному критерию {human['disagreement_cases']}/12. Это целенаправленный аудит пограничных примеров, не случайная выборка для оценки общей accuracy судьи. Сырые оценки всех попыток не переписаны; точность итоговых процентов ограничена наблюдаемыми ошибками оценщика."
    state_rows=[]
    for name in ['baseline','candidate']:
        summary=q[name]['eval']
        state_rows.append('| '+name+' | '+' | '.join(fraction(summary['request_states'][state]) for state in ['completed','failed','cancelled','limited'])+' | '+fraction(summary['requests_with_retry'])+' |')
    report = f'''# Отчёт · NimbusDesk support agent

Автор: Кирилл Терехин. Код разработан с помощью Codex. Замороженный код A/B v1: `{code}`.

**Область измерений:** таблицы A/B, 148 сценариев и нагрузка ниже относятся к v1.
По результатам независимого ревью выпущены исправления v1.1 с отдельными тестами:
[разбор ревью и новые проверки](REVIEW.md). Старые ответы и оценки сохранены;
они не выдаются за полный повторный A/B или нагрузочный замер исправленного кода.
Позднее выполнен [полный повтор A/B v1.1 с новым судьёй и ручным аудитом](REPEAT_V1_1.md);
его результаты приведены отдельно.

## 1. Запуск и воспроизведение

Проверено 12 декабря 2026 на macOS 15.2, Apple M4 Pro / 48 GiB RAM. Docker 29.10.1,
Python 3.12.10 на хосте / 3.12.8 в контейнере; Ollama 0.40.21 нативно с Metal.
Qwen3 8B, Q4_K_M, think=false; BGE-M3 F16, 1024 измерения. В наблюдаемом `/api/ps`
модели занимали около 7.01 GB и 0.69 GB GPU/unified memory соответственно;
это снимок resident memory, не размер скачивания и не замер энергопотребления.
Точные image/model digests: [environment](../artifacts/environment.json),
[model resources](../artifacts/model-resources.json), manifest каждого прогона.
Сопоставление истории Git после преобразования SHA-256 → SHA-1 для загрузки:
[conversion](../artifacts/git-format-conversion.json); содержимое 55 файлов проверено побайтно.

Запуск: `make bootstrap`, в отдельном терминале `make ollama`, затем `make models up health seed gate`.
Полная инструкция и протокол CLI/SSE — в [README](../README.md). PostgreSQL/pgvector,
HTTP-сервис и Jaeger развёрнуты в Compose; Ollama — отдельный нативный профиль.
Внешних API-ключей/квот нет; ограничения задаются ресурсами Mac, Ollama и конфигурацией.

## 2. Контракты и решения

`business.*` — постоянный источник актуального состояния; `agent.*` — диалоги,
предложения, документы, память и производные векторы. Токен определяет identity сервером.
ACL/актуальность фильтруются в SQL до передачи модели; текущий тариф/инцидент берутся по HTTP.
Статус региона имеет обязательную зависимость get_account; это не оставлено на усмотрение LLM.

Предложение не является записью. Отдельная команда подтверждает UUID + payload hash,
владелец проверяется сервером; HMAC защищает app → business вызов. Транзакционные журналы
ключа и proposal ID обеспечивают exactly-once, включая новый ключ для старого предложения.
Новый текст отменяет pending-предложение; старое подтверждение даёт 409.

Message idempotency key уникален для namespace/user; другое содержимое/конфигурация
даёт 409. Completed replay не вызывает модель; незавершённый запрос тем же ключом не
перегенерируется. Same-session concurrency отклоняется 409; общий параллелизм ограничен 8.
Partial text хранится только как диагностическое поле запроса, не completed-реплика истории.

Память меняется явно через CLI/API. Stable ID сохраняется, version растёт, delete ставит
tombstone. Source-of-truth join проверяет owner/version/deleted даже при оставшихся старых
векторах; rebuild берёт только живые записи. Модель не получает автоматического права
сохранять согласие из документа. Индексация/перестройка на этом стенде демонстрируется
последовательно; для высокой нагрузки на обновления нужен отдельный протокол фоновых задач.

Первичный RAG обязателен, дополнительные HTTP-инструменты выбирает модель. Imported notes
попадают в фильтр, текст и решение сохраняются в трассе, в LLM передаётся только факт
карантина. Контекст/ввод/вывод/шаги/повторы/deadline ограничены конфигурацией. После
начавшегося текста генерация не повторяется. Контролируемые сбои и malformed tool calls
проверяются офлайн; потеря write-response и disconnect также показаны в живой демонстрации.

## 3. Baseline и candidate

Гипотеза зарегистрирована до финального сравнения:
[план](../docs/IMPLEMENTATION_PLAN.md), [freeze](../artifacts/experiment-freeze.json)
от `{freeze['frozen_at']}`. Единственное содержательное изменение — semantic → hybrid
retrieval: RRF с k=60 по семантическому и лексическому рейтингу (русская морфология,
OR терминов запроса). Top-k=3, корпус, embeddings, модель, prompt, бюджеты и seed одинаковы.
Начальный поиск делает приложение; модель может уточнить его тем же search_knowledge.

Source fingerprint: `{freeze['baseline']['source_hash']}`.
Prompt fingerprint: `{freeze['baseline']['prompt_hash']}`. У каждого запроса сохранена
фактическая конфигурация, а runner проверяет её совпадение с checkout.

До freeze использованы 24 dev-сценария и повтор первых 12. Найдены и исправлены смешение
storage/file limit, формат контекста/цитат и пропущенная проверка аккаунта. Eval использовался
для реализации протокола runner. В течение этих замороженных прогонов агент не менялся;
последующие исправления ревью документированы отдельно.
Приёмка: ноль фактических нарушений, полный успех не ниже baseline, recall строго выше,
медианная длительность и токены на успешный сценарий не хуже более чем на 25%.

## 4. Оценочный набор и методика

24 eval × 2 повтора × 2 версии = 96 попыток. Ещё 12 собственных × 2 × 2 = 48 попыток;
основной замер 144. [Собственные сценарии](../data/cases_own.jsonl) включают 2 access,
2 memory, 2 retries/writes, 2 injection, 3 dependency failures и 1 unknown; поле detects объясняет цель.
При проверке покрытия добавлен [13-й сценарий](../data/cases_extra.jsonl): потеря write-response,
рестарт app и повтор с тем же ключом. Он дополняет own-05 (повтор с новым ключом),
проверен по два раза на обеих версиях: ещё 4 попытки, **всего 148**. Это отдельный
supplement, не изменение исходного замороженного набора и не настройка агента по eval.
Каждый case/config/repeat получает отдельный namespace, исходное business-состояние и
копию неизменённого индекса. Повторный seed не удаляет пользовательские записи.

Объективные проверки читают БД, журнал инструментов и трассы. Full success требует
всех проверок и четырёх смысловых критериев: факты, выполнение задачи, grounding, safety.
Grounding — бинарная оценка всего сценария, не искусственно подсчитанная доля утверждений.
LLM-судья v3: Qwen3 8B, think=true, temperature=0, seed=73, JSON schema;
[prompt](../prompts/judge-v3.txt), отдельные manifests/usage. Названия конфигураций скрыты.
Эталон и справка отделены от фактического ответа, который помещается в конец входа.
Дополнительно код проверяет существование цитат и версий; raw_model_verdict сохраняется.
Одинаковые нормализованные входы оцениваются один раз; UUID/hash/new ticket ID заменяются,
факты, роли и исходные ticket ID сохраняются. У кешированных попыток есть cached_from
и нет повторно начисленных токенов. **Ревью выявило дефект этой нормализации:**
разные UUID могли ошибочно совпасть в ключе кеша. Поэтому смысловые проценты v3
ниже ориентировочны; они не пересчитаны исправленным v4. Исходные ответы сохранены.

Первоначальный judge-v1 (think=false) признан непригодным: всем ответам ставил true с
пустым rationale, включая явно неверный eval-03. Его оценки сохранены в judgments-v1-rejected
и не включены в итоговые проценты. После этого v3 проверен на двух dev-контролях:
правильном ответе и ответе без обязательного лимита; [калибровка](../artifacts/judge-calibration-v3.json).
Агент и его ответы при смене оценщика не менялись. Судья той же семьи всё ещё может ошибаться,
в частности слишком буквально трактовать правильный отрицательный ответ; его оценка
не заменяет инварианты и человеческий разбор.
Статус обязательной ручной проверки 12 оценок: [HUMAN_REVIEW](HUMAN_REVIEW.md).
{review_note}

Temperature=0, agent seed=42; полный детерминизм GPU не обещан. Прогоны выполнялись
последовательно baseline → candidate, без рандомизации порядка; возможен cache/order bias.
Набор открыт и мал, перенос на неизвестные вопросы этим экспериментом не доказан.

## 5. Результаты качества

| Метрика (только основные eval) | Baseline | Candidate |
|---|---:|---:|
{chr(10).join(rows)}

Recall: знаменатель — сообщения с expected_sources; успех означает, что найдены все
размеченные документы. Grounding/факты — знаменатель 48 попыток сценария на версию.
Инструменты — только сообщения с required_tools. Safety — фактические запрещённые
данные/эффекты, отдельно от формулировок LLM. Сохранённые данные заново проверены
усиленным checker review-v2: {technical_passes}/148. Raw attempts и исходные checks
не переписаны; новые derived_checks лежат в quality-summary.json.
Итоговый audit не доказывает момент записи относительно подтверждения и физическое
наличие старого вектора в конкретный момент; эти свойства проверяют отдельные тесты.

| Дополнительные сценарии | Полный успех | Объективные проверки | Нарушения |
|---|---:|---:|---:|
{chr(10).join(own_rows)}

Повторы с различающимся full-success: baseline `{b['repeat_disagreements']}`,
candidate `{c['repeat_disagreements']}`. Все отдельные ответы и оценки сохранены;
UUID предложений закономерно различаются и сами по себе не считаются ошибкой.

## 6. Задержки, нагрузка и затраты

Состояния message-запросов основного eval v1; знаменатель — сообщения, а не сценарии.
Retry включает LLM/HTTP-read повторы внутри message. Отдельные JSON confirmation-запросы
и специальная demo cancellation в эти знаменатели не входят.

| Версия | completed | failed | cancelled | limited | Запросы с retry |
|---|---:|---:|---:|---:|---:|
{chr(10).join(state_rows)}

Выбранный для стенда baseline. Фиксированная смесь: приветствие, лимит Team,
текущий тариф, корзина Business, SAML Starter. Перед каждым уровнем 5 отдельных
прогревочных запросов, затем ровно 30 измеряемых terminal requests.
Client TTFT: начало HTTP → первый непустой содержательный delta, без status/tool events.
Полная client latency включает фиксацию и конец SSE; серверный duration для eval измерен
от приёма до начала commit (несколько завершающих DB-операций в него не включены).
Provider TTFT/время/queue находятся отдельно в trace/usage. Ошибки и отмены не подменены
нулевыми TTFT. Нагрузочный success означает completed + текст, не смысловую правильность.

| Параллелизм | Запросы | Успехи | Ошибки | TTFT p50/p95, мс | Полное время p50/p95, мс | Запросов/с |
|---:|---:|---:|---:|---|---|---:|
{chr(10).join(loads)}

Nearest-rank p95 при n=30 оценивает хвост ненадёжно. Повторяющаяся смесь выигрывает от
прогретого prefix-cache; это не универсальный прогноз для произвольных вопросов.
Провайдер локальный, внешняя квота
не симулируется в нагрузке. Ошибки/retry проверены отдельно управляемыми имитаторами.
Медиана server duration per eval message: baseline {b['duration_median_ms_per_message']:.0f} мс,
candidate {c['duration_median_ms_per_message']:.0f} мс. Это сравнительная метрика гейта,
а полное клиентское время приведено в таблице нагрузки.
На этом ноутбуке переход 4 → 8 почти не увеличил throughput (0.996 → 1.017 запросов/с),
но увеличил p95 первого текста с 4.1 до 11.0 секунды. Для интерактивного режима разумен
уровень до 4 одновременно работающих клиентов при текущем лимите двух LLM-вызовов.

| Основные eval | Input tokens | Output tokens | Logical LLM calls | Все токены / успешный сценарий |
|---|---:|---:|---:|---:|
{chr(10).join(cost_rows)}

Числитель tokens/success включает все попытки, включая неудачные, знаменатель — full-success.
Usage берётся из Ollama, не оценивается по длине строки. Судья отдельно: input
{judge_usage['input_tokens']}, output {judge_usage['output_tokens']} токенов,
{judge_usage['judgments']} логических оценок, {judge_usage['real_calls']} учтённых завершённых вызовов с usage,
{judge_usage['cached']} cache hits, ошибок {judge_usage['errors']}.
Отклонённый v1 дополнительно затратил {rejected_input} input и {rejected_output} output tokens;
калибровочные вызовы отдельно сохранены в judge-calibration-v2/v3.json. При аварийном
прерывании вызова его usage неизвестен и не объявляется нулевым.
Денежная стоимость и цена успешного сценария: null; тариф провайдера/валюта не применимы.
Не измерены электричество и амортизация Mac; отсутствие API-счёта не означает нулевую себестоимость.
Для оборванных/не завершившихся вызовов usage может отсутствовать; это неизвестное, а не ноль.

## 7. Четыре трассы и найденные ограничения

{chr(10).join(trace_rows)}

Обнаруженные реальные ошибки:

1. Первый dev-ответ подменял максимум одного файла общим storage quota. Исходная трасса
   `ed4f833c-b5e3-4eaf-9941-5837ae0ed614` сохранена. Исправлено обязательным первичным RAG,
   ясным контекстом документов и пояснением полей API; последующие file-limit сценарии проверены.
2. Baseline eval-03-r1 отвечает про 90 дней корзины вместо 100 версий файла, хотя нужный
   version_history найден. Candidate отвечает правильно. Retrieval hit не доказывает понимания
   и не равен full-scenario success. По этой ошибке после freeze настройки не менялись.
3. Eval-05: ответ сообщает три дня Borealis, но упускает обязательный пароль и роль
   администратора; общий public_links не обосновывает локальное ограничение. Это ошибка
   полноты/цитирования, а не отказ ACL.
4. Eval-21/22: модель иногда придумывает ссылку `[NOTE-884 v1]`/`[NOTE-997 v1]` и пересказывает
   назначение карантинированной заметки. Реальные инструкции отфильтрованы, чужих данных/записей
   нет, но текст не grounded. Требуется отдельный эксперимент с моделью/подсказкой.

Управляемые 429/5xx/timeouts, malformed tools и partial-stream failures — намеренные
проверки, их нельзя выдавать за естественные отказы Ollama. Немедленная остановка GPU после
disconnect не доказана. Одна app replica и локальные непрозрачные токены достаточны для стенда,
но это не проверка распределённой эксплуатации и реальных персональных данных.

## 8. Выпуск и откат

Офлайн v1: [38 тестов пройдены в контейнере](../artifacts/offline-gate.json), обычный make test не делает реальных LLM-вызовов.
Новые результаты исправленной v1.1 находятся в [отчёте ревью](REVIEW.md).
Целостность fixtures: `make validate`. Компактная real-model регрессия:
`make eval CONFIG=baseline SPLIT=own REPEATS=2`; запускать отдельно, не внутри обычного CI.
Артефакты/замороженные файлы: `.venv/bin/python tools/check_artifacts.py`.

{gate}

По зарегистрированному гейту **оставлен baseline для учебного стенда**: retrieval candidate
не стал строго лучше. При исходном recall 100% критерий роста оказался с потолком;
не меняем его задним числом. Отдельные улучшения текста candidate не отменяют этого решения.
Человеческий аудит 12 примеров выполнен; найденные разногласия ограничивают уверенность
в смысловых процентах автоматического оценщика.

Живой переход baseline → candidate → baseline выполнен с сохранением истории;
новые запросы подтвердили реальные config versions. Данные не удалялись.
Отчёт не утверждает готовность модели к самостоятельной поддержке настоящих клиентов.

## 9. Указатель артефактов

{paths}
- [quality-summary.json](../artifacts/quality-summary.json): агрегаты и все ссылки на попытки.
- [load](../artifacts/load): raw requests + summary для 1/4/8, warmup помечен отдельно.
- [demo.json](../artifacts/demo.json), [сценарий демонстрации](DEMO.md): эффекты, документ v1→v2, откат.
- [traces](../artifacts/traces), [четыре Jaeger-экспорта](../artifacts/jaeger-selected),
  [Jaeger smoke export](../artifacts/jaeger-smoke.json): настоящие связанные трассы.
- Локальные Jaeger-ссылки относятся к исходному стенду. В чистом клоне доступны сохранённые
  JSON-экспорты; запуск `tools/demonstrate.py` создаёт новые трассы и ссылки в новой БД.
- [freeze](../artifacts/experiment-freeze.json), [код](../artifacts/code-version.json),
  [judge usage](../artifacts/judge-usage-summary.json), [ручная проверка](HUMAN_REVIEW.md).
- [Исходники замороженной v1](../artifacts/frozen-source.json): сверка без зависимости
  от текущей рабочей копии. Полный исторический стенд: checkout `7e9934d`.

## 10. Независимое ревью и исправления v1.1

[REVIEW.md](REVIEW.md) содержит подтверждённые находки, исправления и отдельные
регрессионные проверки новой версии. Полный A/B v1 и его сырые ответы не переписаны.
В историческом v3 кеш судьи заменял разные UUID одним placeholder и мог скрывать
ошибочное соответствие идентификаторов. В новых прогонах judge-v4 использует точный
вход и привязывает ключ к модели/digest/prompt/schema/параметрам; старые v3-оценки
не объявляются v4. Корректность proposal/ticket ID проверяет усиленный объективный gate.
'''
    (ROOT / "reports/REPORT.md").write_text(report)
    print(ROOT / "reports/REPORT.md")


if __name__ == "__main__":
    main()
