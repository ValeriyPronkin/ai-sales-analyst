"""Обёртка LLM: guard → оценка цены → лимит до вызова → провайдер → учёт факта → журнал.

Журнал (JSONL) пишет шаги, токены, рубли и секунды, но не тексты промптов: только хэш и длину.
Провайдеры: mock (CI, тесты), OpenAI-совместимый (DeepSeek). GigaChat — I-20.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from kp_analyst.config import REPO_ROOT, Config, Provider, load_config
from kp_analyst.llm.budget import Budget, Ledger, cost_rub, estimate_tokens
from kp_analyst.llm.guard import Guard, Pseudonymizer
from kp_analyst.metrics.query import clean_db_path

BUILD_DIR = REPO_ROOT / "build"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


@dataclass
class ChatResponse:
    content: str | None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str = ""


class ChatProvider(Protocol):
    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, max_tokens: int
    ) -> ChatResponse: ...


class MockProvider:
    """Детерминированный провайдер без сети. Запоминает, что ему отправили бы, — для тестов guard."""

    def __init__(self, reply: Callable[[list[dict[str, Any]]], ChatResponse] | str = "mock") -> None:
        self.reply = reply
        self.calls: list[list[dict[str, Any]]] = []

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, max_tokens: int) -> ChatResponse:
        self.calls.append(messages)
        if callable(self.reply):
            return self.reply(messages)
        text = json.dumps(messages, ensure_ascii=False)
        return ChatResponse(self.reply, usage=Usage(estimate_tokens(text), estimate_tokens(self.reply)), model="mock")


class OpenAICompatibleProvider:
    def __init__(self, provider: Provider, timeout_s: float = 90.0) -> None:
        if not provider.base_url or not provider.api_key_env:
            raise ValueError(f"{provider.name}: нет base_url или api_key_env")
        self.provider = provider
        self.timeout_s = timeout_s

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, max_tokens: int) -> ChatResponse:
        key = os.environ.get(self.provider.api_key_env or "")
        if not key:
            raise RuntimeError(f"нет ключа в переменной {self.provider.api_key_env} (см. .env.example)")
        body: dict[str, Any] = {
            "model": self.provider.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if tools:
            body["tools"] = tools
        resp = httpx.post(
            f"{self.provider.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json=body,
            timeout=self.timeout_s,
        )
        resp.raise_for_status()
        data = resp.json()
        msg = data["choices"][0]["message"]
        u = data.get("usage") or {}
        cached = u.get("prompt_cache_hit_tokens") or (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return ChatResponse(
            content=msg.get("content"),
            tool_calls=msg.get("tool_calls") or [],
            usage=Usage(int(u.get("prompt_tokens", 0)), int(u.get("completion_tokens", 0)), int(cached)),
            model=str(data.get("model", self.provider.model)),
        )


def make_provider(provider: Provider) -> ChatProvider:
    if provider.kind == "mock":
        return MockProvider()
    if provider.kind == "openai_compatible":
        return OpenAICompatibleProvider(provider)
    # STUB: gigachat-client — клиент GigaChat (OAuth, сертификат, схема в системной инструкции) — I-20
    raise NotImplementedError(f"провайдер {provider.kind} ещё не подключён (I-20)")


class Journal:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path

    def write(self, entry: dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


class LLM:
    def __init__(
        self,
        config: Config | None = None,
        provider_name: str | None = None,
        provider: ChatProvider | None = None,
        guard: Guard | None = None,
        ledger: Ledger | None = None,
        journal: Journal | None = None,
        now: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.config = config or load_config()
        self.provider_cfg = self.config.provider(provider_name)
        self.provider = provider or make_provider(self.provider_cfg)
        self.guard = guard or Guard(Pseudonymizer.from_clean_db(clean_db_path()))
        self.ledger = ledger or Ledger(BUILD_DIR / "ledger.sqlite")
        self.journal = journal or Journal(BUILD_DIR / "journal.jsonl")
        self.now = now or (lambda: dt.datetime.now(dt.UTC))
        self.budget = Budget(self.config, self.ledger, self.now)

    def estimate(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, max_tokens: int) -> float:
        text = json.dumps([messages, tools or []], ensure_ascii=False)
        return cost_rub(self.provider_cfg, self.config.usd_rub, estimate_tokens(text), max_tokens)

    def chat(
        self,
        question_id: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 1500,
        step: str = "",
    ) -> ChatResponse:
        safe = self.guard.prepare(messages)  # RawDataError — до оценки и до вызова
        estimate = self.estimate(safe, tools, max_tokens)
        self.budget.check(question_id, estimate)  # BudgetExceeded — до вызова
        prompt = json.dumps([safe, tools or []], ensure_ascii=False)
        started = time.monotonic()
        resp = self.provider.chat(safe, tools, max_tokens)
        retried = False
        if resp.usage.input_tokens == 0 and resp.usage.output_tokens == 0 and not resp.content and not resp.tool_calls:
            self.budget.check(question_id, estimate)
            resp = self.provider.chat(safe, tools, max_tokens)  # F4: повтор на пустой ответ без токенов
            retried = True
        latency = time.monotonic() - started
        u = resp.usage
        rub = cost_rub(self.provider_cfg, self.config.usd_rub, u.input_tokens, u.output_tokens, u.cached_tokens)
        ts = self.now()
        self.ledger.record(ts, question_id, self.provider_cfg.name, resp.model or self.provider_cfg.model, rub)
        self.journal.write(
            {
                "ts": ts.astimezone(dt.UTC).isoformat(timespec="seconds"),
                "question_id": question_id,
                "step": step,
                "provider": self.provider_cfg.name,
                "model": resp.model or self.provider_cfg.model,
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16],
                "prompt_chars": len(prompt),
                "input_tokens": u.input_tokens,
                "cached_tokens": u.cached_tokens,
                "output_tokens": u.output_tokens,
                "estimate_rub": round(estimate, 4),
                "cost_rub": round(rub, 4),
                "latency_s": round(latency, 2),
                "tool_calls": len(resp.tool_calls),
                "retried": retried,
            }
        )
        return resp
