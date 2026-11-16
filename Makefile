.PHONY: setup install run build eval summary video check lint types test stubs third-party secrets hooks smoke

PORT ?= 8000

install:
	uv sync --frozen

## Одна команда для запуска: ставит зависимости и поднимает сервис на http://localhost:$(PORT)
run: install
	uv run $(if $(wildcard .env),--env-file .env,) uvicorn kp_analyst.app:app --host 0.0.0.0 --port $(PORT)

## Собрать build/clean.db из выгрузки (источник — только чтение). Несколько кусков: KP_SOURCES=a.db:b.db
build: install
	uv run python -m kp_analyst.etl.build

## Прогон кейсов eval/cases.toml через агента (провайдер — как у сервиса: KP_PROVIDER из .env или default_provider).
## Отчёт — build/eval/latest.json. Один кейс: make eval ONLY=O-01
eval: install
	uv run $(if $(wildcard .env),--env-file .env,) python -m kp_analyst.evaluation $(if $(ONLY),--only $(ONLY),)

## Сводка недели для коммерческого директора (I-16). Неделя — любой её день: make summary WEEK=2026-10-25;
## без WEEK — последняя неделя данных. Без модели: make summary NO_LLM=1. Готовая сводка берётся из build/summary/.
summary: install
	uv run $(if $(wildcard .env),--env-file .env,) python -m kp_analyst.summary $(if $(WEEK),--week $(WEEK),) $(if $(NO_LLM),--no-llm,)

## Видео автозаписью (задание 14): VIDEO_Q6="вопрос со стороны" make video → build/video/take-*.mp4 и журнал кадров.
## Нужен ключ модели в .env; браузер — один раз: uv run playwright install chromium. В CI не запускается.
## С голосом по умолчанию (D-77, D-78: Yandex SpeechKit, ключ YANDEX_TTS_API_KEY в .env; без ключа — edge-tts) → ещё
## take-*-voice.mp4; VOICE=0 — без голоса; VOICE_ENGINE=edge — запасной синтез; YANDEX_VOICE=zahar — другой голос.
video: install
	uv run $(if $(wildcard .env),--env-file .env,) python scripts/record_video.py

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

## Первый запуск после клона: зависимости и git-хуки из .githooks
## (pre-commit — gitleaks, pre-push — запрет push в main)
setup: install hooks

hooks:
	git config core.hooksPath .githooks
	@echo "git-хуки включены: .githooks (pre-commit, pre-push)"

## Смоук из чистого окружения: сборка образа и /health
smoke:
	sh scripts/smoke.sh
