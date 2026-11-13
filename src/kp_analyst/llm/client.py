"""Обёртка LLM: guard → оценка цены → лимит до вызова → провайдер → учёт факта → журнал.

Журнал (JSONL) пишет шаги, токены, рубли и секунды, но не тексты промптов: только хэш и длину.
Провайдеры: mock (CI, тесты), OpenAI-совместимый (DeepSeek), GigaChat (I-20). Какой — настройкой
(`KP_PROVIDER` или `default_provider` в `config/providers.toml`), код агента от провайдера не зависит.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import time
import uuid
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
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        require_tool: bool = False,
    ) -> ChatResponse: ...


class MockProvider:
    """Детерминированный провайдер без сети. Запоминает, что ему отправили бы, — для тестов guard."""

    def __init__(self, reply: Callable[[list[dict[str, Any]]], ChatResponse] | str = "mock") -> None:
        self.reply = reply
        self.calls: list[list[dict[str, Any]]] = []
        self.required: list[bool] = []  # требовался ли вызов инструмента на этом шаге (I-13)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        require_tool: bool = False,
    ) -> ChatResponse:
        self.calls.append(messages)
        self.required.append(require_tool)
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

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        require_tool: bool = False,
    ) -> ChatResponse:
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
            if require_tool:
                body["tool_choice"] = "required"  # повтор после ответа без расчёта (I-13)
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


def _gc_schema(node: Any) -> Any:
    """JSON-схема инструмента → подмножество, которое принимает GigaChat: без anyOf/oneOf (берём вариант-массив)."""
    if isinstance(node, list):
        return [_gc_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    for key in ("anyOf", "oneOf"):
        if key in node:
            variants = node[key]
            pick = next((v for v in variants if v.get("type") == "array"), variants[0])
            rest = {k: v for k, v in node.items() if k != key}
            return _gc_schema({**pick, **rest})
    return {k: _gc_schema(v) for k, v in node.items()}


def to_gigachat(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Сообщения и инструменты в формате OpenAI → тело запроса GigaChat (functions, роль function).

    GigaChat принимает системное сообщение только первым — подсказки, которые агент добавляет по ходу
    (контекст, допущения), дописываются к нему. Вызов инструмента — `function_call` у ответа ассистента,
    результат — роль `function` с именем функции; аргументы — объект, а не строка.
    """
    system = [m["content"] for m in messages if m.get("role") == "system" and m.get("content")]
    out: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system)}] if system else []
    names: dict[str, str] = {}
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "assistant" and m.get("tool_calls"):
            for call in m["tool_calls"]:
                fn = call.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args or "{}")
                    except json.JSONDecodeError:
                        args = {}
                names[str(call.get("id", ""))] = str(fn.get("name", ""))
                out.append(
                    {
                        "role": "assistant",
                        "content": m.get("content") or "",
                        "function_call": {"name": fn.get("name"), "arguments": args or {}},
                    }
                )
            continue
        if role == "tool":
            out.append(
                {
                    "role": "function",
                    "name": names.get(str(m.get("tool_call_id", "")), ""),
                    "content": m.get("content") or "{}",
                }
            )
            continue
        out.append({"role": role, "content": m.get("content") or ""})
    body: dict[str, Any] = {"messages": out}
    if tools:
        body["functions"] = [_gc_schema(t.get("function", t)) for t in tools]
        body["function_call"] = "auto"
    return body


# кавычка в текстовом вызове; бывает без «>» («<|superquote|]» — закрывающая скобка массива остаётся своей)
_SUPERQUOTE = re.compile(r"<\|superquote\|>?")
# вызов — с начала строки; до него модель бывает пишет свою строку «Понял как: …»
_TEXT_CALL = re.compile(r"^[ \t]*([A-Za-z_][\w]*)\(\s*(\{.*\})\s*\)", re.S | re.M)


def text_function_call(content: str | None, tools: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Вызов функции, который младшая модель GigaChat вернула текстом: «query_revenue({<|superquote|>by…})».

    Это тот же вызов в другом виде, не ответ: всё, что модель дописала после него, — догадка без данных, её не
    берём. Распознаётся только вызов известного инструмента с разбираемыми аргументами; иначе — обычный текст.
    """
    if not content or not tools or "(" not in content:
        return None
    m = _TEXT_CALL.search(_SUPERQUOTE.sub('"', content))
    if not m:
        return None
    names = {str((t.get("function") or t).get("name")) for t in tools}
    if m.group(1) not in names:
        return None
    raw = m.group(2)
    for end in range(len(raw), 0, -1):  # самый длинный разбираемый JSON-объект с начала
        if raw[end - 1] != "}":
            continue
        try:
            args = json.loads(raw[:end])
        except json.JSONDecodeError:
            continue
        return {"name": m.group(1), "arguments": args} if isinstance(args, dict) else None
    return None


class GigaChatProvider:
    """GigaChat (D-14): токен по OAuth (ключ авторизации из окружения), TLS с сертификатом Минцифры из конфига.

    Токен живёт ~30 минут — держим в памяти и берём новый за минуту до истечения. Ключ и токен — только в
    заголовках; в журнал, ответ и исключения не попадают.
    """

    def __init__(self, provider: Provider, timeout_s: float = 90.0, client: httpx.Client | None = None) -> None:
        extra = provider.extra or {}
        if not provider.base_url or not provider.api_key_env or not extra.get("auth_url"):
            raise ValueError(f"{provider.name}: нет base_url, auth_url или api_key_env")
        self.provider = provider
        self.auth_url = str(extra["auth_url"])
        self.scope = str(extra.get("scope") or "GIGACHAT_API_PERS")
        self.timeout_s = timeout_s
        self._client = client
        self._token: str | None = None
        self._expires_at = 0.0

    def _http(self) -> httpx.Client:
        if self._client is None:
            ca = self.provider.ca_bundle
            if ca is not None and not ca.exists():
                raise RuntimeError(f"нет сертификата Минцифры {ca} (см. README, раздел про GigaChat)")
            self._client = httpx.Client(verify=str(ca) if ca else True, timeout=self.timeout_s)
        return self._client

    def _auth(self) -> str:
        if self._token and time.time() < self._expires_at - 60:
            return self._token
        key = os.environ.get(self.provider.api_key_env or "")
        if not key:
            raise RuntimeError(f"нет ключа в переменной {self.provider.api_key_env} (см. .env.example)")
        resp = self._http().post(
            self.auth_url,
            headers={"Authorization": f"Basic {key}", "RqUID": str(uuid.uuid4()), "Accept": "application/json"},
            data={"scope": self.scope},
        )
        resp.raise_for_status()
        data = resp.json()
        self._token = str(data["access_token"])
        exp = float(data.get("expires_at") or 0)
        self._expires_at = exp / 1000 if exp > 1e11 else (exp or time.time() + 1500)
        return self._token

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        require_tool: bool = False,
    ) -> ChatResponse:
        # «обязательно вызвать функцию» GigaChat не умеет (только auto / none / конкретная функция) —
        # require_tool держится на подсказке в сообщениях (I-13)
        body = {**to_gigachat(messages, tools), "model": self.provider.model, "max_tokens": max_tokens}
        # temperature=0 GigaChat не принимает (нужно > 0); близкий к детерминированному — малый top_p
        body["top_p"] = 0.01
        resp = self._http().post(
            f"{self.provider.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self._auth()}", "Accept": "application/json"},
            json=body,
        )
        if resp.status_code == 401:  # токен отозван раньше срока — один повтор с новым
            self._token = None
            resp = self._http().post(
                f"{self.provider.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self._auth()}", "Accept": "application/json"},
                json=body,
            )
        resp.raise_for_status()
        data = resp.json()
        msg = data["choices"][0]["message"]
        calls = []
        fc = msg.get("function_call") or text_function_call(msg.get("content"), tools)
        if fc:
            args = fc.get("arguments")
            calls.append(
                {
                    "id": f"gc-{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": fc.get("name"),
                        "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False),
                    },
                }
            )
        u = data.get("usage") or {}
        return ChatResponse(
            content=None if fc else msg.get("content"),
            tool_calls=calls,
            usage=Usage(
                int(u.get("prompt_tokens", 0)),
                int(u.get("completion_tokens", 0)),
                int(u.get("precached_prompt_tokens", 0)),
            ),
            model=str(data.get("model", self.provider.model)),
        )


def make_provider(provider: Provider) -> ChatProvider:
    if provider.kind == "mock":
        return MockProvider()
    if provider.kind == "openai_compatible":
        return OpenAICompatibleProvider(provider)
    if provider.kind == "gigachat":
        return GigaChatProvider(provider)
    raise NotImplementedError(f"провайдер {provider.kind} не поддержан")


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
        require_tool: bool = False,
    ) -> ChatResponse:
        safe = self.guard.prepare(messages)  # RawDataError — до оценки и до вызова
        estimate = self.estimate(safe, tools, max_tokens)
        self.budget.check(question_id, estimate)  # BudgetExceeded — до вызова
        prompt = json.dumps([safe, tools or []], ensure_ascii=False)
        started = time.monotonic()
        kw = {"require_tool": True} if require_tool else {}
        resp = self.provider.chat(safe, tools, max_tokens, **kw)
        retried = False
        if resp.usage.input_tokens == 0 and resp.usage.output_tokens == 0 and not resp.content and not resp.tool_calls:
            self.budget.check(question_id, estimate)
            resp = self.provider.chat(safe, tools, max_tokens, **kw)  # F4: повтор на пустой ответ без токенов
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
