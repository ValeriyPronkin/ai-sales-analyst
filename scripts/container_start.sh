#!/bin/sh
# Старт контейнера: собрать clean.db из смонтированной выгрузки (только чтение), затем поднять сервис.
# Нет выгрузки (например, том не смонтирован) — сервис всё равно стартует: /health отвечает, /ask — 503.
set -eu
SOURCE="${KP_SOURCES:-/data/source/sales.db}"
FIRST="${SOURCE%%:*}"
if [ -f "$FIRST" ]; then
  KP_SOURCES="$SOURCE" python -m kp_analyst.etl.build --out "$KP_CLEAN_DB"
else
  echo "container_start: нет выгрузки $FIRST — сервис без данных, /ask вернёт 503" >&2
fi
exec uvicorn kp_analyst.app:app --host 0.0.0.0 --port 8000
