"""HTTP-сервис: страница вопроса (/), /health и POST /ask (S4, S5)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from kp_analyst import __version__
from kp_analyst.agent import build_agent
from kp_analyst.agent.loop import ContextError, served_model
from kp_analyst.config import load_config
from kp_analyst.metrics.query import clean_db_path

app = FastAPI(title="kp-analyst", version=__version__)
INDEX_HTML = Path(__file__).parent / "static" / "index.html"


def provider_name() -> str | None:
    """KP_PROVIDER=mock — ответы без сети и без ключа (CI, смоук); иначе провайдер по умолчанию из конфига."""
    return os.environ.get("KP_PROVIDER") or None


@app.get("/health")
def health() -> dict[str, Any]:
    """Сервис жив и конфиг читается. Ключи не раскрываются — только факт их наличия."""
    config = load_config()
    provider = config.provider(provider_name())
    return {
        "status": "ok",
        "version": __version__,
        "provider": provider.name,
        "model": served_model(provider),
        "model_alias": provider.model,
        "llm_key_present": provider.has_key(),
        "data_ready": clean_db_path().exists(),
    }


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    # Как был понят прошлый вопрос (`understood` из прошлого ответа) — для уточнений «а по Казани?» (D-32)
    context: dict[str, Any] | None = None


@app.post("/ask")
def ask(req: AskRequest) -> dict[str, Any]:
    if not clean_db_path().exists():
        raise HTTPException(503, "нет данных: сначала `make build`")
    try:
        return build_agent(provider_name()).ask(req.question, context=req.context).to_dict()
    except ContextError as exc:
        raise HTTPException(422, f"контекст не принят: {exc}") from exc


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """Одна страница: поле вопроса, ответ, «Считал так», цена и время (D-23: без обязательных настроек)."""
    return INDEX_HTML.read_text(encoding="utf-8")
