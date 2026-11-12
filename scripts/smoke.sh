#!/bin/sh
# Смоук из чистого окружения: собрать образ, поднять, дождаться /health, остановить.
# Если в контейнере есть данные — ещё вопрос в /ask на mock (без сети и расходов).
set -eu
PORT="${PORT:-8000}"
cleanup() { docker compose down --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
KP_PROVIDER=mock docker compose up -d --build
i=0
until HEALTH=$(curl -fsS "http://localhost:${PORT}/health"); do
  i=$((i + 1))
  if [ "$i" -ge 30 ]; then
    echo "smoke: /health не ответил за 60 с" >&2
    docker compose logs >&2
    exit 1
  fi
  sleep 2
done
echo "$HEALTH"
case "$HEALTH" in
  *'"data_ready":true'*)
    ANSWER=$(curl -fsS -X POST "http://localhost:${PORT}/ask" -H 'content-type: application/json' \
      -d '{"question":"Какая выручка?"}')
    case "$ANSWER" in
      *'"status":"ok"'*'"passports":[{'*) echo "smoke: /ask ок" ;;
      *) echo "smoke: /ask без числа и паспорта: $ANSWER" >&2; exit 1 ;;
    esac
    ;;
  *) echo "smoke: данных в контейнере нет — /ask не проверяли" ;;
esac
echo "smoke: ок"
