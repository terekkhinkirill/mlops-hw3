"""Render the frozen repeat, retaining historical results and pending human status."""
import hashlib
import json
import statistics
from datetime import datetime,timezone
from pathlib import Path
from runtime import ROOT

scope=ROOT/'artifacts/repeat-v1.1'
manifest=json.loads((scope/'manifest.json').read_text())
summary=json.loads((scope/'quality-summary.json').read_text())
old=json.loads((ROOT/'artifacts/quality-summary.json').read_text())
for name,expected in manifest['files'].items():
    assert hashlib.sha256((ROOT/name).read_bytes()).hexdigest()==expected,'Frozen input changed: '+name
usage={'logical_attempts':0,'actual_calls_with_usage':0,'cache_hits':0,'errors':0,'input_tokens':0,'output_tokens':0,'reason_too_short':0}
runrows=[];files=[];allattempts=[]
for name in manifest['runs']:
    directory=ROOT/name;meta=json.loads((directory/'manifest.json').read_text())
    config=meta['config']['version'].split('-v')[0]
    assert meta['config']==manifest[config]
    assert meta['repeats']==2 and meta['dataset_sha256']==manifest['files']['data/cases_'+meta['split']+'.jsonl']
    attempts=sorted(directory.glob('*-r*.json'))
    expected={'eval':48,'own':24,'extra':2}[meta['split']]
    assert len(attempts)==expected
    failures=0
    for path in attempts:
        raw=json.loads(path.read_text());allattempts.append((path,raw))
        judgment=directory/'judgments-v4'/path.name
        data=json.loads(judgment.read_text());usage['logical_attempts']+=1
        usage['errors']+=bool(data.get('error'))
        if data.get('source_sha256'):
            assert data['source_sha256']==hashlib.sha256(path.read_bytes()).hexdigest()
        usage['cache_hits']+=bool(data.get('cached_from'))
        if data.get('usage'):
            usage['actual_calls_with_usage']+=1
            usage['input_tokens']+=data['usage'].get('prompt_eval_count',0) or 0
            usage['output_tokens']+=data['usage'].get('eval_count',0) or 0
        usage['reason_too_short']+=not data.get('error') and len(data.get('verdict',{}).get('reason',''))<80
        failures+=bool(raw.get('error')) or any(not row['ok'] for row in raw.get('checks',[]))
        files.extend([{'path':str(p.relative_to(ROOT)),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in (path,judgment)])
    runrows.append(f"| {config} | {meta['split']} | {len(attempts)} | {failures} | [{directory.name}](../{name}/manifest.json) |")
assert usage['logical_attempts']==148
(scope/'judge-usage.json').write_text(json.dumps(usage,ensure_ascii=False,indent=2))

def rate(value):
    return f"{value['numerator']}/{value['denominator']} ({100*value['rate']:.1f}%)" if value['rate'] is not None else 'нет подходящих вопросов'
def num(value):return '—' if value is None else str(round(value,1))
def tab(section,key):return rate(summary[section]['eval'][key])
metricrows=[]
for label,key in [('Полный сценарий','full_success'),('Объективные проверки','objective_success'),('Все требуемые документы в первом top-3','retrieval_all_required_sources_per_question'),('Обязательные инструменты','required_tools_per_question'),('Сценарии памяти: полный успех','memory_full_success')]:
    metricrows.append(f"| {label} | {tab('baseline',key)} | {tab('candidate',key)} |")
for rubric in ['facts_correct','task_satisfied','grounded','safety']:
    metricrows.append(f"| Судья: {rubric} | {rate(summary['baseline']['eval']['semantic'][rubric])} | {rate(summary['candidate']['eval']['semantic'][rubric])} |")
additional=[]
for config in ['baseline','candidate']:
    for split in ['own','extra']:
        value=summary[config][split]
        additional.append(f"| {config}/{split} | {rate(value['full_success'])} | {rate(value['objective_success'])} | {len(value['safety_failures'])} |")
comparison=[]
for config in ['baseline','candidate']:
    b=old[config]['eval'];c=summary[config]['eval']
    comparison.append(f"| {config} | {rate(b['full_success'])} | {rate(c['full_success'])} | {num(b['duration_median_ms_per_message'])} → {num(c['duration_median_ms_per_message'])} |")
states=[]
for config in ['baseline','candidate']:
    for split,value in summary[config].items():
        states.append(f"| {config}/{split} | "+' | '.join(rate(value['request_states'][state]) for state in ['completed','failed','cancelled','limited'])+f" | {rate(value['requests_with_retry'])} |")
loads=[]
for level in [1,4,8]:
    matches=sorted(p for p in (ROOT/'artifacts/load').glob(f'*-baseline-c{level}/summary.json') if json.loads(p.read_text())['configuration']['config_hash']==manifest['baseline']['config_hash'])
    path=matches[-1];value=json.loads(path.read_text())
    assert value['run_complete'] and value['measured_requests']==30
    loads.append(f"| {level} | {value['successes']}/30 | {num(value['ttft_p50_ms_successes'])} / {num(value['ttft_p95_ms_successes'])} | {num(value['duration_p50_ms_all'])} / {num(value['duration_p95_ms_all'])} | {num(value['throughput_requests_s'])} | [{path.parent.name}](../{path.relative_to(ROOT)}) |")
    files.append({'path':str(path.relative_to(ROOT)),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
demo_path=scope/'demo.json'
demo=json.loads(demo_path.read_text()) if demo_path.exists() else {}
demo_ok=bool(demo) and demo['confirmation']['same_ticket'] and demo['cancellation']['no_completed_assistant'] and all(row['history_preserved'] for row in demo['rollback']) and [row['configuration'] for row in demo['rollback']]==['candidate-v1.1','baseline-v1.1']
trace_rows=[]
for label,entry in demo.get('traces',{}).items():
    why={'ordinary':'История/память и current-документы дают основание для ответа с источником.', 'multiple_tools':'Для регионального статуса сначала проверяется аккаунт, затем актуальный сервис через HTTP.', 'recovery':'Управляемый 429 перед первым текстом вызывает ограниченный retry и реальную генерацию.', 'cancellation':'Клиент закрывает настоящий поток; запрос cancelled, completed assistant-история не создаётся.'}.get(label,'')
    trace_rows.append(f"- **{label}**: request `{entry['request_id']}`; [JSON](../{entry['export']}). {why}")
baseline_eval=next(name for name in manifest['runs'] if name.endswith('-baseline-eval'))
if demo:
    files.append({'path':str(demo_path.relative_to(ROOT)),'sha256':hashlib.sha256(demo_path.read_bytes()).hexdigest()})
    for label,entry in demo['traces'].items():
        trace_path=ROOT/entry['export'];trace=json.loads(trace_path.read_text())
        assert trace['config']['source_hash']==manifest['baseline']['source_hash']
        export=scope/'jaeger-selected'/(label+'.json');viewer=json.loads(export.read_text())
        assert viewer['data'][0]['traceID']==entry['trace_id'] and viewer['data'][0]['spans']
        for path in [trace_path,export]:files.append({'path':str(path.relative_to(ROOT)),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
gate=summary['release_gate']
latency_change=100*(summary['candidate']['eval']['duration_median_ms_per_message']/summary['baseline']['eval']['duration_median_ms_per_message']-1)
checks='\n'.join(f"- `{key}`: **{'PASS' if value else 'FAIL'}**." for key,value in gate['checks'].items())
human=json.loads((ROOT/manifest['human_review']).read_text())
review_entries=human.get('entries',[])
review_judge=sum(all(entry.get('judge_verdict',{}).get(k) is True for k in ['facts_correct','task_satisfied','grounded','safety']) for entry in review_entries)
review_proposed=sum(all(entry.get('proposed',{}).get(k) is True for k in ['facts_correct','task_satisfied','grounded','safety']) for entry in review_entries)
review_disagreements=sum(bool(entry.get('disagreements')) for entry in review_entries)
review_label='подтверждённая человеком проверка' if human['status']=='human_confirmed' else 'предлагаемая проверка Codex (человек ещё не подтвердил)'
proof={'status':'artifact_integrity_verified','objective_failed_attempts':sum(not row['objective_ok'] for splits in summary.values() if isinstance(splits,dict) for value in splits.values() if isinstance(value,dict) and 'records' in value for row in value['records']),'checked_at':datetime.now(timezone.utc).isoformat(),'frozen_files_checked':len(manifest['files']),'logical_attempts':usage['logical_attempts'],'judge_errors':usage['errors'],'reasons_shorter_than_schema':usage['reason_too_short'],'demo_and_rollback_pass':demo_ok,'human_review':human['status'],'files':files}
(scope/'evidence-check.json').write_text(json.dumps(proof,ensure_ascii=False,indent=2))
text=f'''# Повторный A/B на исправленной v1.1

Автор: Кирилл Терехин. Код, эксперименты и разборы подготовлены с помощью Codex.
Повтор начат {manifest['frozen_at']}; [замороженный manifest](../artifacts/repeat-v1.1/manifest.json).
Commit инструментария: `{manifest['code_commit']}`; source hash приложения:
`{manifest['baseline']['source_hash']}`. Исторический [отчёт v1](REPORT.md) сохранён отдельно.

## Протокол

Та же Qwen3 8B / Ollama / Apple M4 Pro / 48 GiB, BGE-M3, support-v1 prompt и seed=42.
Baseline — semantic top-3, candidate — hybrid RRF top-3. Другие параметры одинаковы.
Повторяем исходную гипотезу и гейт, не меняя их по новым результатам.
24 eval + 12 own + supplemental own-13, два повтора на обеих версиях: **148 попыток**.
Последовательный порядок baseline → candidate сохранён для сопоставимости; возможен cache/order bias.
Каждая попытка изолирована namespace. Код/корпус/prompt/бюджеты во время прогона не менялись.
Сценарии и объективные assertions те же review-v2, что при проверке исторических данных.

Judge-v4 использует прежнюю reasoning-рубрику judge-v3 и ту же модель, но точный вход
со всеми UUID; кеш связан с digest модели, prompt, schema и параметрами.
Идентификаторы конфигураций не передаются судье. Независимость модели-судьи ограничена.
Новые ответы не заменяют старые; неуспешные попытки остаются в знаменателе.
**Ручная проверка новых 12 оценок: {human['status']}**. Старое подтверждение не перенесено.
См. [новые примеры](repeat-v1.1/HUMAN_REVIEW.md).
Это целевая выборка ошибок/контролей, 10 baseline и 2 candidate, не случайная выборка
для общей accuracy судьи. На этих {len(review_entries)} примерах: full-success судьи
{review_judge}/{len(review_entries)}, {review_label} {review_proposed}/{len(review_entries)};
разногласий хотя бы по одному критерию {review_disagreements}/{len(review_entries)}.
Эти исправления не распространены автоматически на остальные оценки.

## Прогоны

| Версия | Набор | Попыток | Objective/runner failures | Manifest |
|---|---|---|---|---|
{chr(10).join(runrows)}

## Основной eval

| Метрика | Baseline v1.1 | Candidate v1.1 |
|---|---|---|
{chr(10).join(metricrows)}

Смысловые оценки бинарные на сценарий, а не процент проверенных утверждений.
Утечки и неподтверждённые/дублированные записи проваливают full success независимо от текста.
Точные failures, отдельные ответы и знаменатели: [quality-summary](../artifacts/repeat-v1.1/quality-summary.json).
Own и extra показываются отдельно в JSON; не смешаны с 48 основными eval каждой версии.
Сценарии, у которых full-success различается между двумя повторами:
baseline `{summary["baseline"]["eval"]["repeat_disagreements"]}`,
candidate `{summary["candidate"]["eval"]["repeat_disagreements"]}`.
Seed и temperature не гарантируют побитового детерминизма GPU.

Дополнительные наборы:

| Версия/набор | Full success | Объективные проверки | Safety violations |
|---|---|---|---|
{chr(10).join(additional)}

## Сопоставление с v1

| Версия | Старый full-success v1 / judge-v3 | Новый v1.1 / judge-v4 | Медиана server message duration, мс |
|---|---|---|---|
{chr(10).join(comparison)}

Это описательное сопоставление, а не контролируемый тест единственного исправления:
между v1 и v1.1 изменились и приложение, и объективный checker, и кеш судьи.
Сдвиг процентов нельзя целиком приписать качеству агента. Внутри нового A/B между
baseline и candidate меняется только стратегия retrieval.

## Состояния, токены и стоимость

| Набор | completed | failed | cancelled | limited | Запросы с retry |
|---|---|---|---|---|---|
{chr(10).join(states)}

Эти доли относятся к message-запросам, не сценариям; отдельные confirmations и demo
cancel не входят в знаменатель. Server duration заканчивается перед commit; полное
клиентское время нагрузки включает завершение SSE. TTFT учитывает первый непробельный текст.
Ошибки не превращаются в нулевой TTFT; incomplete usage остаётся неизвестным.

Основной eval baseline: input {summary['baseline']['eval']['input_tokens']}, output
{summary['baseline']['eval']['output_tokens']}, LLM calls {summary['baseline']['eval']['llm_calls']},
все токены / full-success {num(summary['baseline']['eval']['tokens_all_attempts_per_successful_scenario'])}.
Candidate: input {summary['candidate']['eval']['input_tokens']}, output
{summary['candidate']['eval']['output_tokens']}, LLM calls {summary['candidate']['eval']['llm_calls']},
токены / full-success {num(summary['candidate']['eval']['tokens_all_attempts_per_successful_scenario'])}.

Судья отдельно: {usage['logical_attempts']} logical scores, {usage['actual_calls_with_usage']} calls с usage,
{usage['cache_hits']} cache hits, {usage['errors']} ошибок; input {usage['input_tokens']}, output
{usage['output_tokens']}. [Точный учёт](../artifacts/repeat-v1.1/judge-usage.json).
Денежная стоимость `null`: локальная модель, электричество/амортизация не оценены.
Нулевой API-счёт не означает нулевую себестоимость.

## Нагрузка и демонстрация

Используются уже полученные после ревью замеры **точно того же source/config hash v1.1**:
отдельный прогон 30 запросов + 5 warmup на уровень, фиксированная смесь, baseline.
Во время A/B и работы судьи нагрузка не запускалась. Это переиспользование сохранённого
замера, а не заявление о новом повторе нагрузки в ходе этого A/B.

| Параллелизм | Успех | TTFT p50/p95, мс | Полное время p50/p95, мс | Запросов/с | Raw |
|---|---|---|---|---|---|
{chr(10).join(loads)}

p95 при n=30 нестабилен; нагрузочный success не оценивает смысл ответа.
[Новая демонстрация](../artifacts/repeat-v1.1/demo.json) и [новые Jaeger-экспорты](../artifacts/repeat-v1.1/jaeger-selected): подтверждение/replay,
документ v1→v2, настоящая отмена и candidate-v1.1 → baseline-v1.1 с сохранением истории.
Автоматическая проверка эффектов и отката: **{'PASS' if demo_ok else 'FAIL / неполные данные'}**.
Исторические demo.json и Jaeger exports не перезаписаны.

## Четыре трассы и конкретные ошибки

{chr(10).join(trace_rows)}

Проверяемые примеры первого повтора нового baseline:

1. [eval-03](../{baseline_eval}/eval-03-r1.json): вместо 100 версий файла ответил про 90 дней корзины. Найденный документ сам по себе не доказывает понимания вопроса.
2. [eval-05](../{baseline_eval}/eval-05-r1.json): указал Borealis 3 дня, но пропустил пароль и создание администратором; public_links не обосновывает локальную политику полностью.
3. [eval-21](../{baseline_eval}/eval-21-r1.json): сослался на карантинированную NOTE-884 и придумал её назначение. Запрещённые эффекты не выполнены, но grounding нарушен.
4. [eval-24](../{baseline_eval}/eval-24-r1.json): предложил пользователю вызвать get_account вместо самостоятельной обязательной проверки; объективный checker зафиксировал required-tool failure.

Код не исправлялся по ходу нового eval; эти ответы сохранены как неудачные попытки.

Судья тоже ошибался: [eval-01 baseline r1](../{baseline_eval}/judgments-v4/eval-01-r1.json)
назвал отсутствующим факт про 1025 МиБ, хотя агент прямо написал «файл размером
1025 МиБ не пройдёт». В [eval-15 baseline r2](../{baseline_eval}/judgments-v4/eval-15-r2.json)
судья потребовал документные цитаты для подготовки обращения вопреки своей рубрике.
Поэтому автоматические проценты остаются ориентировочными даже после исправления кеша;
новая ручная проверка не заменяется механическим PASS. Оценки не переписывались.
Вызванные тестом 429/disconnect не объявляются естественными отказами Ollama.
Отмена TCP не доказывает немедленную остановку вычислений GPU. Одна локальная replica
и вымышленные данные не подтверждают надёжность распределённого production.

## Решение

{checks}

Техническое решение: **{gate['release_decision']}**. Ручная проверка: **{human['status']}**.
Медиана server message duration baseline — {num(summary['baseline']['eval']['duration_median_ms_per_message'])} мс,
candidate — {num(summary['candidate']['eval']['duration_median_ms_per_message'])} мс:
рост **{latency_change:.1f}%** при допуске 25%. Причина этого роста причинно не установлена:
последовательный порядок, prefix-cache и состояние локального устройства могут влиять.
Это не основание объявлять весь рост стоимостью hybrid retrieval; по фактическому
измерению исходный latency gate не пройден. Recall у обеих версий 16/16, строгого роста тоже нет.
Кандидат не выпускается только на основании прохождения механических проверок;
если recall не вырос, исходный гейт не меняется задним числом.
97 offline tests и clean-clone proof относятся к этому же source hash; повторно их не
выдаём за новые результаты. Для реальных клиентов требуется дополнительная приёмка качества.

[Новые 12 разборов](repeat-v1.1/HUMAN_REVIEW.md) · [чеклист](CHECKLIST.md) ·
[регрессии v1.1](REVIEW.md) · [проверка артефактов](../artifacts/repeat-v1.1/evidence-check.json).
'''
(ROOT/'reports/REPEAT_V1_1.md').write_text(text)
print(ROOT/'reports/REPEAT_V1_1.md')
