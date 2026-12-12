"""Render post-review evidence without mixing it with the original v1 experiment."""
import json
import sys
from datetime import datetime, timezone

from runtime import ROOT
sys.path.insert(0,str(ROOT))
from nimbus.config import configuration

config=configuration('baseline')
clean=json.loads((ROOT/'artifacts/review/clean-clone.json').read_text())
live=json.loads((ROOT/'artifacts/review/live-regression.json').read_text())
assert clean['success'] and live['configuration']==config
assert all(row['ok'] for row in live['checks'])
load=[]
for level in [1,4,8]:
    paths=sorted(p for p in (ROOT/'artifacts/load').glob(f'*-baseline-c{level}/summary.json') if json.loads(p.read_text())['configuration']['config_hash']==config['config_hash'])
    if not paths:raise SystemExit('Missing post-review load: '+str(level))
    path=paths[-1];data=json.loads(path.read_text())
    assert data['run_complete'] and data['measured_requests']==30
    load.append({'path':str(path.relative_to(ROOT)),**data})
proof={'checked_at':datetime.now(timezone.utc).isoformat(),'agent_code_commit':clean['commit'],'configuration':config,'scope':'v1.1 targeted offline/real-model/load regression, not a complete repeated A/B quality comparison','clean_clone':'artifacts/review/clean-clone.json','live_checks':len(live['checks']),'load_runs':[row['path'] for row in load],'historical_v1_commit':'e33153b5ddfcad682d908b802e5d9ab8a2bdfd53','historical_release_commit':'7e9934d2d4c49c0132eb78c1b462384b338c18e5'}
(ROOT/'artifacts/review/provenance.json').write_text(json.dumps(proof,ensure_ascii=False,indent=2))
rows=[]
for data in load:
    def n(key):
        value=data.get(key)
        return '—' if value is None else str(round(value,1))
    rows.append(f"| {data['concurrency']} | {data['successes']}/{data['measured_requests']} | {n('ttft_p50_ms_successes')} / {n('ttft_p95_ms_successes')} | {n('duration_p50_ms_all')} / {n('duration_p95_ms_all')} | [{data['path'].split('/')[-2]}](../{data['path']}) |")
text=f'''# Независимое ревью и проверка v1.1

12 декабря 2026 три субагента независимо проверили код, экспериментальные артефакты
и соответствие заданию. Найденные ошибки исправлены. Ответственный автор: Кирилл Терехин;
разработка и ревью выполнены с помощью Codex.

**Результат:** чистый клон поднят, повторный seed безопасен, **97 тестов прошли**.
На настоящей Qwen3 через Ollama прошли **{len(live['checks'])} целевые проверки**; нагрузка
проверена отдельно на уровнях 1/4/8. Полный A/B и ручная проверка 12 оценок в основном
[отчёте](REPORT.md) относятся к исходной v1. На момент этого ревью полный A/B исправленной v1.1
ещё не проводился. Позднее выполнен [полный повтор v1.1](REPEAT_V1_1.md) с новой ручной
проверкой; исходные проценты v1 не перенесены на новую версию.

## Подтверждённые ошибки и исправления

| Область | Найденная проблема | Исправление и проверка |
|---|---|---|
| Удаление/замена памяти | Старый факт мог вернуться через completed-историю той же сессии, хотя векторный поиск его уже исключал. | Общие owner locks, барьер времени изменения памяти и source_hash истории. Тесты stale векторов, history и живой цикл old → new → delete. |
| Параллельное состояние | Rebuild мог состязаться с изменением памяти; поздняя старая версия документа могла снова стать current. | Согласованный порядок namespace/owner/document locks, проверка версии источника и выбор максимальной версии в транзакции. |
| Жизненный цикл SSE | Ошибка admission/setup/commit/export или ASGI send могла оставить слот, соединение либо upstream-поток занятыми. | Ограниченный shielded cleanup и явное закрытие всей цепочки генераторов до освобождения ресурсов. Проверены ошибки заголовков и тела, cancellation, зависшее завершение и следующий запрос. |
| Общий admission | Подтверждения и служебные операции могли занимать весь pool без общего ограничения. | Единый лимит тяжёлых endpoints, включая подтверждения, память, поиск и rebuild; deadline включает setup. |
| Запись и восстановление | Business уже создал ticket, но процесс не успел отметить proposal confirmed; новый текст делал его superseded, и повтор терял receipt. | Подписанный receipt-only восстанавливает только существующую запись. Same/new key возвращают прежний ticket; без receipt — 409 без создания. Проверены owner, hash, подпись, downgrade режима и конфликт ключа. |
| Приветствие и TTFT | Чистое приветствие делало лишний retrieval, пробельный delta мог засчитаться первым токеном. | Greeting bypass и первый непустой текст; регрессии provider/API/живого запроса. |
| Объективный оценщик | Проверки недостаточно связывали текст, SSE, trace, proposal и реальные эффекты. PASS мог не отражать подмену ID или некорректный терминальный поток. | Новые проверки ACL, owner/version/deleted, payload hash, UUID, подтверждений и SSE; mutation-тесты; ненулевой exit при провале. |
| Кеш судьи | Нормализация разных UUID в один placeholder могла скрыть неверную ссылку и дать неподходящий cache hit. | V4 хранит точные ID и связывает кеш с digest модели, prompt, schema и параметрами; прежние v3 результаты сохранены отдельно. |
| Нагрузочный клиент | Ошибка создания сессии могла потеряться, прерванный прогон мог выглядеть полным. | Для каждой начатой попытки сохраняется terminal row; partial run явно неполный, ошибки входят в denominator. 6 тестов клиента. |
| Отчёт и секреты | Не были явно показаны распределения состояний/ретраев; repr Identity содержал токен. | Отдельные агрегаты состояний/ретраев, версии и происхождение измерений; token исключён из repr. |

## Проверки исправленного кода

Код приложения: `{clean['commit']}`. Source hash: `{config['source_hash']}`.
Точные параметры и указатели: [provenance](../artifacts/review/provenance.json).

[Чистый клон](../artifacts/review/clean-clone.json) создан из этого commit без общей .git,
с новой .env, venv и отдельными Docker network/volumes/портами. Выполнены bootstrap,
`make up`, health, seed дважды и `make gate`: fixtures валидны, **97 passed**.
После проверки удалены только временные тома проверочного Compose-проекта;
данные основного стенда сохранены. Образы и зависимости использовали локальный кеш,
так что это не замер холодного скачивания из интернета.

Обычные тесты используют реальную тестовую PostgreSQL и имитаторы LLM/embeddings;
запрещают реальные HTTP-вызовы провайдера. Crash-window воспроизведён остановкой
после business commit в тесте, без принудительного убийства OS-процесса и без отказа БД.
Отдельно проверены ASGI send failures и strongly retained upstream generator, чтобы
результат не зависел от сборки мусора Python.

[Живая регрессия](../artifacts/review/live-regression.json): реальная Qwen3, отдельный
namespace, greeting без memory/retrieval, сохранённый факт в ответе/истории,
замена с тем же stable ID и новой версией, удаление в той же сессии без старого факта
в контексте модели, поздняя старая версия документа и матрица business ACL.
Все {len(live['checks'])} assertions прошли. Это целевые проверки поведения, не оценка общего качества.

## Новая нагрузка v1.1

Тот же Mac, нативная Ollama/Metal и фиксированная смесь пяти запросов. На каждом уровне
5 прогревочных и 30 измеряемых запросов. TTFT — до первого непробельного delta,
ошибки не исключаются из success denominator. TTFT рассчитан по успешным ответам,
полное время — по всем измеряемым попыткам.
Задержки сообщения не включают создание сессии, которое записано отдельным полем.

| Параллелизм | Успех | TTFT p50 / p95, мс | Полное время p50 / p95, мс | Сырые результаты |
|---|---|---|---|---|
{chr(10).join(rows)}

При n=30 оценка p95 нестабильна. Эти замеры не доказывают смысловую правильность
ответов и не подменяют прежний A/B; параллельно другие LLM-эксперименты не запускались.

## Границы исторических доказательств

Все **148 исходных попыток v1** повторно проверены усиленными объективными assertions,
проверяемых нарушений не найдено; добавлены состояния каждого запроса и HTTP-ретраи.
Изначальные case JSON и оценки судьи не переписаны. [Frozen source](../artifacts/frozen-source.json)
содержит 27 фактически использованных файлов, сверенных с исходными SHA-256 и историческим commit.

Это не доказывает отсутствие ошибки в v1: сохранённые результаты не содержат полных
снимков БД/векторов и write ledger после каждого шага. По ним нельзя строго подтвердить
временной порядок всех записей, отсутствие старой памяти в любой возможной истории
или корректность при произвольной гонке. Именно эти края проверены отдельными регрессиями.

Исторические v3 semantic scores остаются **ориентировочными**: кеш нормализовал UUID,
а судья той же семьи ошибался, включая разногласия с человеком. V4 не применялся задним
числом к этим оценкам. Усиленный объективный gate проверяет ID отдельно, но не заменяет
новое смысловое оценивание. Ручное подтверждение Кириллом относится ровно к исходным
12 примерам в [HUMAN_REVIEW.md](HUMAN_REVIEW.md).

Повторить целевые проверки: `make gate`, `.venv/bin/python tools/review_live.py`,
`make load CONFIG=baseline CONCURRENCY=1` (затем 4/8). Новые полные eval/judge-v4
следует сохранять отдельно с новой ручной проверкой. `make report` восстанавливает
исходный исторический отчёт v1, не смешивая версии.
'''
(ROOT/'reports/REVIEW.md').write_text(text)
print(ROOT/'reports/REVIEW.md')
