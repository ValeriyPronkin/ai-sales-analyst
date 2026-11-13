"""П-6, П-7, П-9, П-14, П-22 (D-58): ответ сходится с итогом, период-уточнение со сравнением, мелкие оговорки —
в паспорт, средний чек, значение фильтра без учёта регистра."""

from __future__ import annotations

from pathlib import Path

from kp_analyst.agent.loop import major_caveats, run_tool, tail_line, tool_payload
from kp_analyst.metrics.query import query
from test_agent import make_agent, scripted, text, tool_call


def test_tail_line_by_code(clean_db: Path) -> None:
    p = tool_payload(run_tool({"by": ["client"]}))
    assert tail_line("Лидер — client#1.", [p]) == "Остальные: 1 группа на 700 ₽ (35,0 % итога)."
    assert tail_line("client#1 и client#2.", [p]) is None  # все названы
    assert tail_line("Лидер — client#1, остальные мелкие.", [p]) is None  # модель сама сказала про хвост


def test_minor_caveats_only_in_passport() -> None:
    caveats = ["Клиенты не из CRM: 11 строк на 26 817 ₽.", "Дубли: 396 строк на 1 678 752 ₽.", "Без суммы."]
    assert major_caveats(caveats, 7_400_000) == ["Дубли: 396 строк на 1 678 752 ₽.", "Без суммы."]
    must = "Исправлен масштаб: 3 строк, склад W, 01.02–02.02.2025, ×1/100 … дают 10 ₽."
    assert major_caveats([must], 7_400_000) == [must]  # обязательная — при любой сумме


def test_avg_check_and_case_insensitive_filter(clean_db: Path) -> None:
    r = query(filters={"region": "альфа"}, db=clean_db)
    assert r.outcome == "ok" and r.passport.filters == {"region": ["Альфа"]} and (r.total, r.orders) == (1300, 2)
    p = tool_payload(r)
    assert (p["avg_check"], p["avg_per_client"]) == (650.0, 1300.0)


def test_period_only_followup_compares(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    ctx = {"metric": "revenue", "filters": {}, "month_from": "2025-02", "month_to": "2025-02", "by": ["client"]}
    agent.ask("А в январе 2025?", context=ctx)
    assert any("меняет только период" in str(m.get("content")) for m in mock.calls[0])
    agent2, mock2 = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    agent2.ask("А по Бете?", context=ctx)
    assert not any("меняет только период" in str(m.get("content")) for m in mock2.calls[0])
