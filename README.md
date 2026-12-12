# NimbusDesk · MLOps HW3

Агент поддержки с RAG, междиалоговой памятью, проверяемыми HTTP-инструментами,
подтверждением действий и настоящим потоковым ответом локальной Qwen3 через Ollama.
Автор: Кирилл Терехин. [Условие](ASSIGNMENT.md), [отчёт](reports/REPORT.md).
Все данные NimbusDesk вымышленные.

## Запуск из чистого клона на Mac

Проверяемое окружение: Apple M4 Pro / 48 GiB RAM, macOS 15.2, Docker Desktop Linux/arm64,
Python 3.12, Ollama 0.40.21. Qwen3 8B занимает около 5.2 GB, BGE-M3 — 1.2 GB;
дополнительно нужны место под Docker-образы/БД и интернет для первой установки.
Дискретная NVIDIA GPU и ключ внешнего API не нужны. Нативная Ollama использует Metal;
на другой машине задержки следует измерить заново. CPU-инференс может быть медленным.

Установить и запустить Docker Desktop. Если CLI не найден:
`export PATH="/Applications/Docker.app/Contents/Resources/bin:$PATH"`.
Установить Ollama из официального приложения или `brew install --cask ollama`.
Для точного профиля измерений завершить приложение Ollama и оставить отдельный терминал
с `make ollama` (профиль `profiles/ollama-native.env`). Второй сервер на 11434 не нужен.

```bash
make bootstrap  # venv, pinned requirements.lock, случайные локальные токены в .env
make models     # Ollama должна работать: qwen3:8b + bge-m3
make up
make health
make seed
make seed       # повтор безопасен: не стирает диалоги и новые обращения
make gate       # fixtures + офлайн-тесты; LLM не вызывается
make chat
```

`make up` сохраняет тома. `make down` останавливает Docker-стек с сохранением данных.
**`make clean` удаляет только тома данного Compose-проекта — БД и Jaeger. Диалоги,
память, обращения и внутренние трассы из этих томов будут потеряны.** Файлы `artifacts/`,
`.env` и модели Ollama сохраняются. Нативный процесс Ollama останавливается отдельно.
Не загружать `.env` в Git. Все тестовые пользовательские токены генерируются bootstrap;
регистрация и личные ключи проверяющего не требуются. Обычные тесты работают без LLM.

## Сервисы и состояние

```mermaid
flowchart LR
    CLI[CLI] -->|HTTP + SSE| A[Agent FastAPI]
    A -->|chat / embed| O[Ollama · native Metal]
    A --> P[(PostgreSQL + pgvector)]
    A -->|validated HTTP tools| B[Business FastAPI]
    B --> P
    A -->|OpenTelemetry| J[Jaeger]
```

| Компонент | Адрес | Назначение |
|---|---|---|
| Agent API / Swagger | http://127.0.0.1:8083/docs | SSE, сессии, память, подтверждения |
| Business API | `domain:8081` внутри Compose | отдельный HTTP-сервис актуального состояния |
| PostgreSQL 17 + pgvector | 127.0.0.1:5433 | постоянные данные и векторный индекс |
| Jaeger | http://127.0.0.1:16686 | связанные OpenTelemetry-трассы |
| Ollama | http://127.0.0.1:11434 | нативный Metal-инференс и embeddings |

Схема `business` хранит аккаунты, статусы, обращения и журнал идемпотентных записей.
Схема `agent` хранит сессии, запросы, сообщения, предложения, документы, память и векторы.
`agent.memories` — источник истины; индекс проверяется по owner, stable ID, версии и deleted.
Старый вектор не возвращает удалённый или заменённый факт. Перестройка читает только
действующие записи. Seed идемпотентен и не удаляет созданные пользователями данные.

Непрозрачный токен определяет пользователя/организацию/роль на сервере. Alice и Anton —
разные пользователи Aurora; Olga — её оператор; Boris — Borealis. Пользователь читает
свои диалоги и обращения, оператор — обращения своей организации. Аргументы инструментов
не принимают identity, произвольные URL, SQL или shell. HTTP-результаты проверяются
по схемам. Диалоги и память не разделяются между пользователями.

Поиск фильтрует доступ и current до формирования контекста. Chunk 600 символов, overlap 100;
BGE-M3, 1024 измерения; k=3. Imported notes реально обнаруживаются, но карантинируются
как недоверенные инструкции; трасса сохраняет текст и причину. Первичный RAG выполняет
приложение, затем LLM выбирает дополнительные инструменты. Максимум: документы 10000
символов (отбрасываем конец рейтинга), история 2400 (последние целые завершённые сообщения),
память 1800. Финальный payload ограничен 32000 байтами до вызова, контекст модели — 8192
токенами. Для статуса региона аккаунт проверяется как обязательная зависимость.

## CLI и подтверждение

```bash
.venv/bin/python tools/client.py chat 'Какой максимальный размер файла на Team?'
.venv/bin/python tools/client.py --user boris chat 'Сейчас работает вход в нашей организации?'
.venv/bin/python tools/client.py remember client_os Linux
.venv/bin/python tools/client.py chat 'Для какой ОС я просил инструкции?'  # новый диалог
.venv/bin/python tools/client.py forget client_os
.venv/bin/python tools/client.py new
# Подставить выданный UUID вместо SESSION:
.venv/bin/python tools/client.py --session SESSION chat 'Подготовь обращение: поиск не находит report.csv'
.venv/bin/python tools/client.py --session SESSION proposals
# Подставить proposal_id и payload_hash из ответа:
.venv/bin/python tools/client.py confirm PROPOSAL_ID PAYLOAD_HASH --idempotency-key confirm-1
# Повтор с тем же ключом возвращает тот же ticket_id, без нового обращения.
```

Предложение связано с владельцем, UUID сессии и хэшем конкретного payload. Свободное «да»
не авторизует create_ticket. Любое новое текстовое сообщение консервативно делает pending
предложение устаревшим; нужно подготовить и подтвердить новое. Сервер подписывает запись
HMAC; бизнес-сервис проверяет подпись и транзакционно обеспечивает exactly-once по proposal
ID и ключу. Один ключ с другим содержимым даёт 409. Потеря ответа после commit допускает повтор.

Ключ message уникален в `(namespace,user_id)` и связан с сессией, текстом и конфигурацией.
Завершённый запрос воспроизводится без новой генерации; тот же ключ для running/failed/
cancelled/limited даёт 409. Для новой попытки нужен новый ключ. Одновременный запрос в одной
сессии даёт 409, другие сессии работают параллельно.

## SSE, сбои и бюджеты

`POST /sessions/{id}/messages`: JSON text/idempotency_key, Bearer token. События request
(ID), status (инструмент), delta (реальный текст LLM), proposal, error, done. Состояния:
running, completed, cancelled, failed, limited. Assistant-история пишется только при completed.
После disconnect закрывается HTTP-поток модели, запрос отменяется, блокировка освобождается.
Гарантировать момент прекращения GPU-вычислений внутри Ollama после закрытия TCP нельзя.
После рестарта незавершённые запросы помечаются cancelled. Частичный ответ не склеивается
с повторной генерацией. 429/5xx/transport retried максимум два раза только до первого текста
или tool call, с backoff/Retry-After и общим deadline.

На запрос: 4000 символов пользовательского ввода, 5 LLM-вызовов, 8 инструментов, 2 одинаковых
вызова, 180 секунд, 640 output tokens за вызов и 1800 суммарно. Остаток token budget передаётся
до следующего вызова. Максимум 8 запросов приложения и 2 вызова LLM на конфигурацию;
перегрузка даёт 429. Полный список в configs/baseline.json. Usage Ollama — фактические
prompt_eval_count/eval_count; стоимость null с причиной: нет оценки денег за оборудование
и электричество. Это не заявление о нулевой себестоимости.

## Проверки и эксперименты

```bash
make test                           # имитаторы LLM/embeddings, реальная локальная БД
make eval CONFIG=baseline SPLIT=dev REPEATS=1
make eval CONFIG=baseline            # 24 eval cases × 2
make eval CONFIG=candidate
make eval CONFIG=baseline SPLIT=own   # 12 собственных × 2
make eval CONFIG=candidate SPLIT=own
make eval CONFIG=baseline SPLIT=extra # 13-й случай: потеря ответа + restart + повтор
make eval CONFIG=candidate SPLIT=extra
make judge RUNS='artifacts/eval/RUN_BASELINE artifacts/eval/RUN_CANDIDATE'
make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
make load CONFIG=baseline CONCURRENCY=8
make use CONFIG=candidate
make use CONFIG=baseline              # контролируемый откат, тома сохраняются
make report                           # отчёт из сохранённых данных, без LLM
```

Не запускать два eval одновременно: сценарий памяти специально рестартует app.
Каждый case/repeat получает отдельный namespace, business fixtures и копию неизменённого
индекса. Данные работающих пользователей не очищаются. Настройка делается по dev.
Baseline/candidate отличаются только semantic vs hybrid retrieval (RRF семантического
и лексического рейтинга, k=3). Гипотеза и критерии — в docs/IMPLEMENTATION_PLAN.md,
зафиксированы до итоговых eval. Сохраняются отдельные попытки, ответы, состояния, tool log,
контекст, usage, хэши исходников/подсказки/набора и digest моделей. Судья оценивает смысл
отдельно от инвариантов БД; prompt и схема версионируются. Автооценка не заменяет проверку
12 оценок человеком; её статус явно указан в отчёте.

Нагрузка: фиксированная смесь пяти запросов, 5 отдельных прогревочных и 30 измеряемых
запросов на уровень 1/4/8. Клиентский TTFT — от начала HTTP до первого непустого delta;
status и tool calls не учитываются. Provider TTFT измеряется отдельно внутри вызова.
Неопределённость p95 при n=30 велика. Нагрузочный success означает завершённый ответ,
смысл оценивается отдельно.

Трассы: artifacts/traces/{request_id}.json и Jaeger с поиском по request.id. Секреты
редактируются; вымышленные данные остаются читаемыми. Такое логирование реальных
персональных данных потребует отдельной политики хранения. Итоговые пути, демонстрация,
методика и ограничения — в отчёте.
