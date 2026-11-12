.PHONY: install run build eval check lint types test stubs third-party secrets hooks smoke

PORT ?= 8000

install:
	uv sync --frozen

## Одна команда для запуска: ставит зависимости и поднимает сервис на http://localhost:$(PORT)
run: install
	uv run $(if $(wildcard .env),--env-file .env,) uvicorn kp_analyst.app:app --host 0.0.0.0 --port $(PORT)

## Собрать build/clean.db из выгрузки (источник — только чтение). Несколько кусков: KP_SOURCES=a.db:b.db
build: install
	uv run python -m kp_analyst.etl.build

## Прогон кейсов eval/cases.toml через агента (модель по умолчанию; без расходов — KP_PROVIDER=mock).
## Отчёт — build/eval/latest.json. Один кейс: make eval ONLY=O-01
eval: install
	uv run $(if $(wildcard .env),--env-file .env,) python -m kp_analyst.evaluation $(if $(ONLY),--only $(ONLY),) $(if $(KP_PROVIDER),--provider $(KP_PROVIDER),)

## Всё, что проверяет CI, кроме смоука в Docker
check: lint types test stubs third-party secrets

lint:
	uv run ruff check .
	uv run ruff format --check .

types:
	uv run mypy

test:
	uv run pytest -q

stubs:
	uv run python scripts/check_stubs.py

third-party:
	uv run python scripts/check_third_party.py

secrets:
	gitleaks git --no-banner --redact

## Pre-commit хук: gitleaks по индексу перед каждым коммитом
hooks:
	sh scripts/install_hooks.sh

## Смоук из чистого окружения: сборка образа и /health
smoke:
	sh scripts/smoke.sh
