.PHONY: install run build eval check lint types test stubs third-party secrets hooks smoke

PORT ?= 8000

install:
	uv sync --frozen

## Одна команда для запуска: ставит зависимости и поднимает сервис на http://localhost:$(PORT)
run: install
	uv run $(if $(wildcard .env),--env-file .env,) uvicorn kp_analyst.app:app --host 0.0.0.0 --port $(PORT)

## STUB: etl-build — ETL (task/data → clean.db) появится в S2
build:
	@echo "make build: ETL ещё не реализован (S2)" >&2; exit 1

## STUB: eval-runner — раннер eval появится в S5
eval:
	@echo "make eval: раннер ещё не реализован (S5)" >&2; exit 1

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
