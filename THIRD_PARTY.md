# Сторонние компоненты

Положение, п. 4.4, 4.8, 9.1. Весь код в репозитории написан в ходе спринта; код из прошлых проектов не копировался.
Раздел «Python-зависимости» CI сверяет с `pyproject.toml` (`scripts/check_third_party.py`): прямые зависимости,
лицензия — из метаданных пакета. Транзитивные зависимости и точные версии — в `uv.lock`.

## Python-зависимости

| Пакет | Версия | Лицензия | Зачем |
|---|---|---|---|
| fastapi | >=0.115 | MIT | HTTP API: `/health`, `/ask` |
| uvicorn | >=0.30 | BSD-3-Clause | ASGI-сервер |
| httpx | >=0.27 | BSD-3-Clause | HTTP-клиент к API LLM; тестовый клиент FastAPI |
| mypy | >=1.11 | MIT | dev: проверка типов |
| pytest | >=8.3 | MIT | dev: тесты |
| ruff | >=0.6 | MIT | dev: линтер и форматтер |
| playwright | >=1.65 | Apache-2.0 | dev: автозапись видео (`scripts/record_video.py`), браузер Chromium ставится отдельно |
| imageio-ffmpeg | >=0.8 | BSD-2-Clause | dev: ffmpeg для перевода записи webm → mp4 (без монтажа) |
| edge-tts | >=7.0 | LGPL-3.0 | dev: запасной синтез голоса видео (`scripts/voice.py`, D-78); онлайн-сервис Microsoft Edge, без ключа; уходит только текст фраз из `docs/VIDEO.md`; в CI не запускается |
| hatchling | >=1.25 | MIT | сборка пакета |

## Прочие компоненты

| Компонент | Лицензия / условия | Зачем |
|---|---|---|
| uv | MIT / Apache-2.0 | менеджер зависимостей |
| gitleaks | MIT | поиск секретов в pre-commit и CI |
| Docker-образ `python:3.12-slim` | PSF и лицензии пакетов Debian | образ для запуска |
| GitHub Actions `actions/checkout`, `actions/setup-python` | MIT | CI |
| DeepSeek API | условия сервиса DeepSeek | основная LLM (D-14) |
| GigaChat API | условия сервиса Сбера | российская LLM (D-14) |
| Данные `task/` и `eval/` | материалы организаторов и партнёра | данные кейса, только чтение |

## Внешние сервисы (не Python-пакеты)

| Сервис | Условия | Зачем |
|---|---|---|
| Yandex SpeechKit (Yandex Cloud), API v1 `tts:synthesize` | платный облачный сервис; ключ API сервисного аккаунта в `.env` (`YANDEX_TTS_API_KEY`), в git нет | голос видео (D-78): в облако уходит только текст фраз сценария из `docs/VIDEO.md`, данных Партнёра там нет; вызов — через `httpx`, без SDK |
