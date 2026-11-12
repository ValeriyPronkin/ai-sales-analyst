FROM python:3.12-slim

RUN pip install --no-cache-dir uv==0.12.24 \
    && useradd --create-home --uid 1000 app

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY config ./config
RUN uv sync --frozen --no-dev && chown -R app:app /app

USER app
ENV PATH="/app/.venv/bin:$PATH" \
    KP_CONFIG=/app/config/providers.toml \
    PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "kp_analyst.app:app", "--host", "0.0.0.0", "--port", "8000"]
