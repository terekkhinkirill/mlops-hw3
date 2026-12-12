.PHONY: bootstrap ollama models up health seed test test-local eval load down clean use chat validate gate judge report
PY := .venv/bin/python
CONFIG ?= baseline
CONCURRENCY ?= 4
SPLIT ?= eval
REPEATS ?= 2

bootstrap:
	python3 tools/manage.py bootstrap
ollama:
	python3 tools/serve_ollama.py
models:
	python3 tools/manage.py models
up:
	python3 tools/manage.py up
health:
	$(PY) tools/manage.py health
seed:
	$(PY) tools/manage.py seed
test:
	$(PY) tools/manage.py test
test-local:
	$(PY) -m pytest -q
eval:
	$(PY) tools/evaluate.py --config $(CONFIG) --split $(SPLIT) --repeats $(REPEATS)
load:
	$(PY) tools/load.py --config $(CONFIG) --concurrency $(CONCURRENCY)
down:
	python3 tools/manage.py down
clean:
	python3 tools/manage.py clean
use:
	python3 tools/manage.py use --config $(CONFIG)
chat:
	$(PY) tools/client.py chat 'Привет! Чем ты можешь помочь?'
validate:
	python3 tools/validate_data.py
gate: validate test
judge:
	$(PY) tools/judge.py $(RUNS)
report:
	$(PY) tools/build_report.py
