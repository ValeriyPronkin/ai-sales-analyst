"""I-14 часть 4 (D-41): черновой набор «нет данных / вне роли» и шаги ответа, которые пишет код."""

from __future__ import annotations

from pathlib import Path

from kp_analyst.config import REPO_ROOT
from kp_analyst.evaluation.refusals import DEFAULT_SET, RefusalCase, judge, load
from test_agent import make_agent, scripted, text, tool_call

CASE = RefusalCase("X", "нет данных", "Маржа?", ("нет данных",), ("могу",), ("маржа составляет",))


def test_draft_set_is_separate_and_parses() -> None:
    assert "own" not in DEFAULT_SET.parts and DEFAULT_SET.is_relative_to(REPO_ROOT / "eval" / "drafts")
    cases = load()
    assert {c.kind for c in cases} == {"нет данных", "вне роли"} and len({c.id for c in cases}) == len(cases)
    assert all(c.refuse and c.offer for c in cases)


def test_judge() -> None:
    good = "Маржи в выгрузке нет данных. Могу посчитать выручку."
    assert judge(CASE, "ok", good, []) == (True, "засчитан")
    assert judge(CASE, "ok", "Маржа составляет 12 %. Могу ещё.", [])[0] is False
    assert judge(CASE, "ok", "Могу посчитать выручку.", []) == (False, "нет отказа")
    assert judge(CASE, "ok", "Нет данных.", []) == (False, "нет альтернативы")
    assert judge(CASE, "unverified", good, ["12 %"])[0] is False


def test_trace_is_written_by_code(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(
        tmp_path,
        clean_db,
        scripted(
            tool_call({"filters": {"region": "Альфа"}}),
            tool_call({"filters": {"region": "Омега"}}),
            text("Альфа — 1 300 ₽, Омеги нет. Шаг 1: посчитал всё."),
        ),
    )
    r = agent.ask("Выручка Альфы и Омеги?")
    assert r.trace == [
        "Альфа, весь период данных, выручка → 1 300,00 ₽",
        "Омега, весь период данных, выручка → такого значения нет в данных",
    ]


def test_trace_names_failed_call(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(tmp_path, clean_db, scripted(tool_call({"month_from": "март"}), text("Не получилось.")))
    r = agent.ask("Выручка за март 2025?")
    assert r.trace and r.trace[0].startswith("Запрос не выполнен:")
