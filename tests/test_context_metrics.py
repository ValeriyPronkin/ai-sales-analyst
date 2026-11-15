"""Б-1 (D-52): разговор не ломается после ответа не по выручке. Цепочка через API для каждой метрики инструментов:
вопрос с этой метрикой → уточнение с её `understood` как `context` → ответ без ошибки и без «не учтён»."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from kp_analyst.agent.loop import (
    CLIENTS_TOOL,
    COMPARE_TOOL,
    COMPLETENESS_TOOL,
    CONTEXT_DROPPED,
    CONTEXT_METRICS,
    DISCOUNT_TOOL,
    MANAGERS_TOOL,
    PLAN_TOOL,
    RETURNS_TOOL,
    TONNAGE_TOOL,
    TOOL_NAME,
    TOOL_NAMES,
)
from test_agent import make_agent, scripted, text, tool_call
from test_plan import plan_db  # noqa: F401 — фикстура: выгрузка с планом

FIRST: dict[str, tuple[str, dict[str, Any], str]] = {
    TOOL_NAME: ("revenue", {"filters": {"region": "Альфа"}}, "Выручка Альфы — 1 300 ₽."),
    COMPARE_TOOL: (
        "revenue",
        {"by": "client", "a_from": "2025-01", "a_to": "2025-01", "b_from": "2025-02", "b_to": "2025-02"},
        "Выручка изменилась.",
    ),
    PLAN_TOOL: ("plan_fact", {"month_from": "2025-01", "month_to": "2025-01"}, "Не выполнила Бета."),
    CLIENTS_TOOL: ("clients", {}, "Клиенты посчитаны."),
    MANAGERS_TOOL: ("managers", {}, "Менеджеры посчитаны."),
    TONNAGE_TOOL: ("tonnage", {"month_from": "2025-01", "month_to": "2025-02"}, "Тоннаж посчитан."),
    DISCOUNT_TOOL: ("discount", {"by": "region", "month_from": "2025-01", "month_to": "2025-02"}, "Скидки посчитаны."),
    COMPLETENESS_TOOL: (
        "completeness",
        {"filters": {"region": "Альфа"}, "date_from": "2025-02-03", "date_to": "2025-02-09"},
        "Выгрузка проверена.",
    ),
    RETURNS_TOOL: ("returns", {"by": "region", "month_from": "2025-01", "month_to": "2025-02"}, "Возвраты посчитаны."),
}


def test_every_tool_is_covered() -> None:
    assert set(FIRST) == TOOL_NAMES
    assert {m for m, _a, _t in FIRST.values()} == set(CONTEXT_METRICS)


@pytest.mark.parametrize("tool", sorted(FIRST))
def test_followup_after_each_metric(
    tool: str,
    tmp_path: Path,
    plan_db: Path,  # noqa: F811 — фикстура из test_plan
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kp_analyst.app as app_mod

    metric, args, answer = FIRST[tool]
    agent, _ = make_agent(
        tmp_path,
        plan_db,
        scripted(
            tool_call(args, name=tool), text(answer), tool_call({"filters": {"region": "Бета"}}), text("Бета — 700 ₽.")
        ),
    )
    monkeypatch.setattr(app_mod, "build_agent", lambda _p=None: agent)
    client = TestClient(app_mod.app)
    first = client.post("/ask", json={"question": "Первый вопрос"})
    assert first.status_code == 200
    ctx = first.json()["understood"]
    assert ctx["metric"] == metric
    second = client.post("/ask", json={"question": "А по Бете?", "context": ctx})
    assert second.status_code == 200
    body = second.json()
    assert CONTEXT_DROPPED not in body["answer"] and body["status"] == "ok"
