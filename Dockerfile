FROM python:3.12-slim

RUN pip install --no-cache-dir uv==0.12.24 \
    && useradd --create-home --uid 1000 app

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY config ./config
COPY scripts/container_start.sh ./scripts/
RUN uv sync --frozen --no-dev && chown -R app:app /app

USER app
ENV PATH="/app/.venv/bin:$PATH" \
    KP_CONFIG=/app/config/providers.toml \
    KP_CLEAN_DB=/app/build/clean.db \
    PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["sh", "/app/scripts/container_start.sh"]
