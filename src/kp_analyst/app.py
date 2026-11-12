"""HTTP-сервис: /health и POST /ask (S4)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from kp_analyst import __version__
from kp_analyst.agent import Agent, demo_mock_reply
from kp_analyst.config import load_config
from kp_analyst.llm import LLM, MockProvider
from kp_analyst.metrics.query import clean_db_path

app = FastAPI(title="kp-analyst", version=__version__)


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
        "model": provider.model,
        "llm_key_present": provider.has_key(),
        "data_ready": clean_db_path().exists(),
    }


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


def make_agent() -> Agent:
    config = load_config()
    name = provider_name()
    mock = MockProvider(demo_mock_reply) if config.provider(name).kind == "mock" else None
    return Agent(LLM(config, provider_name=name, provider=mock))


@app.post("/ask")
def ask(req: AskRequest) -> dict[str, Any]:
    if not clean_db_path().exists():
        raise HTTPException(503, "нет данных: сначала `make build`")
    return make_agent().ask(req.question).to_dict()
