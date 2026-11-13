"""I-14: сравнение двух периодов — разница, вклад, ушедшие и новые считает код (D-37)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS, _sale, make_source
from kp_analyst.etl.build import build
from kp_analyst.metrics.compare import compare
from kp_analyst.metrics.query import QueryError
from test_agent import make_agent, scripted, text, tool_call


@pytest.fixture(autouse=True)
def _observed_window(churn_window) -> None:  # type: ignore[no-untyped-def]
    """В синтетике после периода A — 1 месяц: «ушёл» = нет покупок за него (окно П-21 — 1 месяц)."""
    churn_window(1)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """conftest-выгрузка + клиент 3 только в январе (ушёл) и клиент 4 только в феврале (новый)."""
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.executemany(
        f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})",
        [_sale("O-5", 1, "2025-01", 3, 400), _sale("O-6", 1, "2025-02", 4, 150)],
    )
    conn.executemany(
        "INSERT INTO clients VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (3, "ООО Третья", "", "Опт", "Бета", "M7", "A", "", "2024-01-01", "1"),
            (4, "ООО Четвёртая", "", "Опт", "Бета", "M7", "A", "", "2024-01-01", "1"),
        ],
    )
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_change_breakdown_lost_and_new(db: Path) -> None:
    r = compare(by="client", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-02", db=db)
    # январь: 1000 + 500 + 400 = 1900; февраль: 300 + 200 (пустой статус) + 150 = 650; отменённый 9999 не входит
    assert (r.a.total, r.b.total, r.change, r.change_pct) == (1900, 650, -1250, -65.8)
    rows = {row["client"]: row for row in r.rows}
    # падение: −700 −300 −400 = −1400, рост: +150; доля client#1 во всём падении — 50 %
    assert (r.decline, r.growth) == (-1400, 150)
    assert rows["client#1"]["change"] == -700 and rows["client#1"]["share_pct"] == 50.0
    assert rows["client#4"]["share_pct"] == 100.0
    assert rows["client#3"]["status"] == "ушёл" and rows["client#3"]["change_pct"] == -100
    assert rows["client#4"]["status"] == "новый" and rows["client#4"]["change_pct"] is None
    assert {k: r.lost[k] for k in ("count", "of", "a", "a_per_month")} == {
        "count": 1,
        "of": 3,
        "a": 400,
        "a_per_month": 400,
    }
    assert r.new["count"] == 1
    assert sum(row["change"] for row in r.rows) == pytest.approx(r.change)
    assert sum(row["share_pct"] for row in r.rows if row["change_per_month"] < 0) == pytest.approx(100, abs=0.2)


def test_slice_and_tail(db: Path) -> None:
    r = compare(
        by="client",
        filters={"region": "Бета"},
        a_from="2025-01",
        a_to="2025-01",
        b_from="2025-02",
        b_to="2025-02",
        limit=1,
        db=db,
    )
    assert (r.a.total, r.b.total) == (900, 350)  # Альфы (клиент 1) в срезе нет
    assert r.rows[-1]["client"] == "прочие" and r.rows[-1]["groups_merged"] == 2
    assert sum(row["change"] for row in r.rows) == pytest.approx(r.change)


def test_bad_arguments(db: Path) -> None:
    with pytest.raises(QueryError):
        compare(by="month", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-02", db=db)
    with pytest.raises(QueryError):
        compare(by="client", a_from="2025-02", a_to="2025-01", b_from="2025-02", b_to="2025-02", db=db)
    r = compare(
        by="client",
        filters={"region": "Гамма"},
        a_from="2025-01",
        a_to="2025-01",
        b_from="2025-02",
        b_to="2025-02",
        db=db,
    )
    assert r.outcome == "no_entity"


def test_agent_uses_compare_and_numbers_are_sourced(tmp_path: Path, db: Path) -> None:
    args = {"by": "client", "a_from": "2025-01", "a_to": "2025-01", "b_from": "2025-02", "b_to": "2025-02"}
    good = "Выручка упала на 1 250 ₽ (−65,8 %): client#1 −700 ₽ (50 % падения), client#3 ушёл (400 ₽)."
    agent, mock = make_agent(tmp_path, db, scripted(tool_call(args, name="compare_revenue"), text(good)))
    r = agent.ask("Почему в феврале 2025 выручка ниже, чем в январе 2025?")
    assert r.status == "ok", (r.issues, r.unverified)
    assert r.answer.splitlines()[0] == (
        "Понял как: все регионы, изменение выручки: январь 2025 → февраль 2025 по клиентам"
    )
    assert r.understood and r.understood["compare"] == {
        "a_from": "2025-01",
        "a_to": "2025-01",
        "b_from": "2025-02",
        "b_to": "2025-02",
    }
    # в «Считал так» — итоги обоих периодов и само изменение
    assert [p.get("metric") for p in r.passports] == ["revenue", "revenue", "revenue_change"]
    tool_msg = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert tool_msg["change"] == -1250 and tool_msg["lost"]["count"] == 1

    # число, которого инструмент не давал (модель посчитала сама), — не подтверждено
    bad = "Выручка упала на 1 250 ₽, client#1 дал 61 % падения."
    agent, _ = make_agent(tmp_path, db, scripted(tool_call(args, name="compare_revenue"), text(bad)))
    assert agent.ask("Почему в феврале 2025 выручка ниже, чем в январе 2025?").status == "unverified"


def test_compare_context_round_trip(tmp_path: Path, db: Path) -> None:
    """«Понял как» сравнения возвращается контекстом следующего вопроса и принимается (D-32)."""
    from kp_analyst.agent.loop import ContextError, clean_context

    ctx = {
        "metric": "revenue",
        "filters": {},
        "month_from": "2025-01",
        "month_to": "2025-02",
        "by": ["client"],
        "compare": {"a_from": "2025-01", "a_to": "2025-01", "b_from": "2025-02", "b_to": "2025-02"},
    }
    assert clean_context(ctx) == ctx
    with pytest.raises(ContextError):
        clean_context({**ctx, "compare": {"a_from": "январь"}})
