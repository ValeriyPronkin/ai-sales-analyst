"""I-20: GigaChat подключается настройкой — OAuth, формат functions, разбор ответа. Без сети (MockTransport)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from kp_analyst.agent.loop import tool_args, with_understood_line
from kp_analyst.config import load_config
from kp_analyst.llm.client import GigaChatProvider, OpenAICompatibleProvider, make_provider, to_gigachat

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_revenue",
            "description": "выручка",
            "parameters": {
                "type": "object",
                "properties": {
                    "filters": {
                        "type": "object",
                        "additionalProperties": {
                            "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]
                        },
                    }
                },
            },
        },
    }
]


def _provider(monkeypatch: pytest.MonkeyPatch, handler: Any) -> tuple[GigaChatProvider, list[httpx.Request]]:
    monkeypatch.setenv("GIGACHAT_CREDENTIALS", "dGVzdDp0ZXN0")
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    cfg = load_config().provider("gigachat_lite")
    return GigaChatProvider(cfg, client=httpx.Client(transport=httpx.MockTransport(wrapped))), seen


def _auth_ok() -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok-1", "expires_at": 4102444800000})


def test_provider_chosen_by_config_not_code() -> None:
    cfg = load_config()
    assert isinstance(make_provider(cfg.provider("gigachat")), GigaChatProvider)
    assert isinstance(make_provider(cfg.provider("gigachat_lite")), GigaChatProvider)
    assert isinstance(make_provider(cfg.provider("deepseek")), OpenAICompatibleProvider)
    assert cfg.provider("gigachat_lite").price.currency == "RUB"


def test_messages_converted_to_gigachat_format() -> None:
    messages = [
        {"role": "system", "content": "правила"},
        {"role": "user", "content": "выручка Казани"},
        {"role": "system", "content": "контекст: март"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "query_revenue", "arguments": '{"a": 1}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"total": 5}'},
    ]
    body = to_gigachat(messages, TOOLS)
    out = body["messages"]
    # системное — одно и первым: подсказки по ходу дописаны к нему
    assert [m["role"] for m in out] == ["system", "user", "assistant", "function"]
    assert out[0]["content"] == "правила\n\nконтекст: март"
    assert out[2]["function_call"] == {"name": "query_revenue", "arguments": {"a": 1}}
    assert out[3] == {"role": "function", "name": "query_revenue", "content": '{"total": 5}'}
    fn = body["functions"][0]
    assert fn["name"] == "query_revenue"
    assert "anyOf" not in json.dumps(fn)  # GigaChat не принимает anyOf — берётся вариант-массив
    assert fn["parameters"]["properties"]["filters"]["additionalProperties"]["type"] == "array"


def test_oauth_then_function_call_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/oauth"):
            assert req.headers["Authorization"] == "Basic dGVzdDp0ZXN0"
            assert req.headers["RqUID"]
            assert b"scope=GIGACHAT_API_PERS" in req.content
            return _auth_ok()
        assert req.headers["Authorization"] == "Bearer tok-1"
        body = json.loads(req.content)
        assert body["model"] == "GigaChat-2"
        assert body.get("function_call") == ("auto" if "functions" in body else None)
        return httpx.Response(
            200,
            json={
                "model": "GigaChat-2:2.0",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "function_call": {
                                "name": "query_revenue",
                                "arguments": {"filters": {"region": ["Казань"]}},
                            },
                        },
                        "finish_reason": "function_call",
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "precached_prompt_tokens": 40},
            },
        )

    prov, seen = _provider(monkeypatch, handler)
    resp = prov.chat([{"role": "user", "content": "x"}], TOOLS, 100)
    assert resp.content is None
    assert resp.tool_calls[0]["function"]["name"] == "query_revenue"
    assert json.loads(resp.tool_calls[0]["function"]["arguments"]) == {"filters": {"region": ["Казань"]}}
    assert (resp.usage.input_tokens, resp.usage.output_tokens, resp.usage.cached_tokens) == (100, 10, 40)
    prov.chat([{"role": "user", "content": "y"}], None, 100)
    assert sum(r.url.path.endswith("/oauth") for r in seen) == 1  # токен живой — второй раз не запрашиваем


def test_expired_token_refreshed_once_on_401(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"chat": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/oauth"):
            return _auth_ok()
        calls["chat"] += 1
        if calls["chat"] == 1:
            return httpx.Response(401, json={"message": "token expired"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ответ"}}], "usage": {}})

    prov, seen = _provider(monkeypatch, handler)
    assert prov.chat([{"role": "user", "content": "x"}], None, 100).content == "ответ"
    assert sum(r.url.path.endswith("/oauth") for r in seen) == 2


def test_no_key_is_error_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIGACHAT_CREDENTIALS", raising=False)

    def handler(req: httpx.Request) -> httpx.Response:  # pragma: no cover — сети быть не должно
        raise AssertionError("вызов без ключа")

    prov = GigaChatProvider(
        load_config().provider("gigachat_lite"), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(RuntimeError, match="GIGACHAT_CREDENTIALS"):
        prov.chat([{"role": "user", "content": "x"}], None, 100)


def test_empty_filter_values_dropped() -> None:
    args = tool_args('{"filters": {"region": ["Казань"], "warehouse": [""], "channel": "", "category": [" "]}}')
    assert args["filters"] == {"region": ["Казань"]}


def test_answer_on_same_line_as_models_understood_kept() -> None:
    out = with_understood_line("Понял как: Казань, март 2026, выручка. 8,43 млн ₽.", "Понял как: код")
    assert out == "Понял как: код\n\n8,43 млн ₽."
    assert with_understood_line("Понял как: Казань, март 2026\n\n8,43 млн ₽.", "Понял как: код").endswith("8,43 млн ₽.")


def test_text_form_function_call_is_a_call_not_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # GigaChat-2 иногда пишет вызов текстом, с битым токеном кавычки, и дописывает выдуманное число
    leaked = (
        "Понял как: Самара, март 2026, выручка\n\n"
        "query_revenue(\n {\n <|superquote|>filters<|superquote|>: {<|superquote|>region<|superquote|>: "
        "[<|superquote|>Самара<|superquote|]},\n <|superquote|>month_from<|superquote|>: "
        "<|superquote|>2026-03<|superquote|>\n} )\n\nВ Самаре 12,34 млн рублей."
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/oauth"):
            return _auth_ok()
        return httpx.Response(200, json={"choices": [{"message": {"content": leaked}}], "usage": {}})

    prov, _ = _provider(monkeypatch, handler)
    resp = prov.chat([{"role": "user", "content": "x"}], TOOLS, 100)
    assert resp.content is None  # догадка после вызова в ответ не идёт
    assert json.loads(resp.tool_calls[0]["function"]["arguments"]) == {
        "filters": {"region": ["Самара"]},
        "month_from": "2026-03",
    }
    # неизвестная функция или обычный текст со скобками — это текст
    assert prov.chat([{"role": "user", "content": "x"}], [], 100).tool_calls == []
