"""HTTP-сервис. В S1 — только /health; /ask появится в S4."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from kp_analyst import __version__
from kp_analyst.config import load_config

app = FastAPI(title="kp-analyst", version=__version__)


@app.get("/health")
def health() -> dict[str, Any]:
    """Сервис жив и конфиг читается. Ключи не раскрываются — только факт их наличия."""
    config = load_config()
    provider = config.provider()
    return {
        "status": "ok",
        "version": __version__,
        "provider": provider.name,
        "model": provider.model,
        "llm_key_present": provider.has_key(),
    }
