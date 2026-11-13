"""D-38: когорта клиентов, средние в месяц, менеджер в CRM, уволенный менеджер, сезон без года (цепочка O-08)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import DICTS, make_source
from kp_analyst.agent.loop import ContextError, clean_context, understood_text
from kp_analyst.agent.question import season_hint
from kp_analyst.etl.build import build
from kp_analyst.metrics.compare import compare
from kp_analyst.metrics.query import query
from test_agent import make_agent, scripted, text, tool_call

M1 = "manager#M1"


def _row(order: str, month: str, client: int, amount: float, manager: str) -> tuple[Any, ...]:
    return (order, 1, f"{month}-10", client, 10, 1.0, "шт", amount, amount, 0.0, "WX", 2, manager)


@pytest.fixture(autouse=True)
def _observed_window(churn_window) -> None:  # type: ignore[no-untyped-def]
    """В синтетике после периода A — 2 месяца: «ушёл» = нет покупок за них (окно П-21 — 2 месяца)."""
    churn_window(2)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """M1 уволен 2025-01-31. Его клиенты 11, 12, 13 в CRM так и остались за ним.

    Январь: 11, 12, 13 покупают через M1, 14 — через M2. Февраль–март: 11 покупает через M2 (перешёл), 12 и 13 —
    ничего (ушли), 14 — как раньше.
    """
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.execute("DELETE FROM sales_lines")
    rows = [
        _row("A1", "2025-01", 11, 300, "M1"),
        _row("A2", "2025-01", 12, 200, "M1"),
        _row("A3", "2025-01", 13, 100, "M1"),
        _row("A4", "2025-01", 14, 400, "M2"),
        _row("B1", "2025-02", 11, 150, "M2"),
        _row("B2", "2025-03", 11, 150, "M2"),
        _row("B3", "2025-02", 14, 400, "M2"),
        _row("B4", "2025-03", 14, 400, "M2"),
    ]
    conn.executemany(f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})", rows)
    conn.executemany(
        "INSERT INTO clients VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (c, f"ООО Клиент-{c}", "", "Опт", "Альфа", m, "A", "", "2024-01-01", "1")
            for c, m in [(11, "M1"), (12, "M1"), (13, "M1"), (14, "M2")]
        ],
    )
    conn.executemany(
        "INSERT INTO managers VALUES (?,?,?,?,?,?)",
        [
            ("M1", "Первый Менеджер", "Альфа", "", "2020-01-01", "2025-01-31"),
            ("M2", "Второй Менеджер", "Альфа", "", "2021-01-01", None),
        ],
    )
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def cohort() -> dict[str, Any]:
    return {"filters": {"manager": M1}, "month_from": "2025-01", "month_to": "2025-01"}


def test_cohort_lost_counts_any_manager(db: Path) -> None:
    """«Её клиенты ушли» — нет покупок ни через кого; перешедший к другому менеджеру не считается ушедшим."""
    r = compare(by="client", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-03", cohort=cohort(), db=db)
    assert {k: r.lost[k] for k in ("count", "of", "a", "a_per_month")} == {
        "count": 2,
        "of": 3,
        "a": 300,
        "a_per_month": 300,
    }
    assert (r.lost["no_purchase_in_b"], r.lost["window_months"]) == (2, 2)
    rows = {row["client"]: row for row in r.rows}
    assert rows["client#11"]["status"] == "" and rows["client#11"]["b_per_month"] == 150
    assert "client#14" not in rows  # не из когорты
    assert r.passport["managers"][M1]["fire_date"] == "2025-01-31"


def test_unequal_periods_compared_per_month(db: Path) -> None:
    r = compare(by="manager", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-03", db=db)
    assert (r.months_a, r.months_b) == (1, 2)
    assert r.change is None  # итоги 1 и 2 месяцев несравнимы
    assert r.per_month == {"a": 1000, "b": 550, "change": -450, "change_pct": -45.0}
    rows = {row["manager"]: row for row in r.rows}
    assert rows[M1]["change_per_month"] == -600 and rows[M1]["share_pct"] == 100.0
    assert rows["manager#M2"]["change_per_month"] == 150 and rows["manager#M2"]["share_pct"] == 100.0
    assert r.passport["top_decline"] == {"manager": M1, "share_pct": 100.0}


def test_crm_manager_and_fired_caveat(db: Path) -> None:
    r = query(by=["crm_manager"], cohort=cohort(), month_from="2025-01", month_to="2025-03", db=db)
    rows = {row["crm_manager"]: row for row in r.rows}
    assert rows[M1]["clients"] == 3 and r.clients == 3
    (note,) = [c for c in r.passport.caveats if c.startswith("Клиенты за уволенным")]
    assert f"3 клиентов среза в CRM до сих пор записаны за {M1} (увольнение 2025-01-31)" in note
    assert r.passport.managers[M1]["crm_clients"] == 3
    assert r.passport.returns["amount"] is None  # для когорты возвраты не считаются
    # менеджер продажи — другое измерение: в феврале–марте клиент 11 покупает через M2
    by_sale = query(by=["manager"], cohort=cohort(), month_from="2025-02", month_to="2025-03", db=db)
    assert [row["manager"] for row in by_sale.rows] == ["manager#M2"]


def test_agent_must_say_clients_stuck_on_fired_manager(tmp_path: Path, db: Path) -> None:
    args = {"by": ["crm_manager"], "cohort": cohort(), "month_from": "2025-01", "month_to": "2025-03"}
    for answer, status in (
        ("За manager#M1 записаны 3 клиента.", "unverified"),
        ("За manager#M1 записаны 3 клиента; manager#M1 уволен(а), клиентов не передали.", "ok"),
    ):
        agent, _ = make_agent(tmp_path, db, scripted(tool_call(args), text(answer)))
        r = agent.ask("На кого записаны клиенты первого менеджера в январе 2025?")
        assert r.status == status, (answer, r.issues, r.unverified)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (
            "Почему Самара с лета просела?",
            "с 2026-06 до конца данных (2026-10). База сравнения — предыдущий сезон: 2026-03..2026-05",
        ),
        ("Как прошла весна?", "весна. Это последний такой сезон в данных: 2026-03..2026-05"),
        ("Как прошла зима?", "2025-12..2026-02"),
        ("Почему с лета 2025 просела?", None),  # год назван — подсказка не нужна
        ("Выручка Казани за март", None),
    ],
)
def test_season_without_year(question: str, expected: str | None) -> None:
    hint = season_hint(question, "2025-01", "2026-10")
    assert (hint is None) if expected is None else (hint is not None and expected in hint)


def test_context_keeps_cohort_and_focus() -> None:
    ctx = {
        "metric": "revenue",
        "filters": {},
        "month_from": "2025-01",
        "month_to": "2025-03",
        "by": ["client"],
        "cohort": {"filters": {"manager": [M1]}, "month_from": "2025-01", "month_to": "2025-01"},
        "focus": {"manager": M1, "share_pct": 80.5},
    }
    assert clean_context(ctx) == ctx
    with pytest.raises(ContextError):
        clean_context({**ctx, "cohort": {"filters": {"нет": "x"}, "month_from": "2025-01", "month_to": "2025-01"}})
    with pytest.raises(ContextError):
        clean_context({**ctx, "focus": {"sql": "DROP TABLE sales"}})
    line = understood_text({**ctx, "filters": {"region": ["Альфа"]}})
    assert line == f"Понял как: Альфа, клиенты {M1} (покупали в январь 2025), январь — март 2025, выручка по клиентам"


@pytest.mark.parametrize("manager_dim", ["manager", "crm_manager"])
def test_client_churn_with_manager_filter_is_cohort_by_code(db: Path, manager_dim: str) -> None:
    """D-50: «её клиенты ушли» — по всем менеджерам, даже если модель дала фильтр manager, а не cohort.

    11 перешёл к M2 — не ушёл; 12 и 13 ушли. Без когорты по фильтру M1 «ушли» бы все трое.
    """
    r = compare(
        by="client",
        a_from="2025-01",
        a_to="2025-01",
        b_from="2025-02",
        b_to="2025-03",
        filters={"region": "Альфа", manager_dim: M1},
    )
    assert (r.lost["count"], r.lost["of"], r.lost["a"]) == (2, 3, 300.0)
    assert r.passport["cohort"] == {"filters": {manager_dim: [M1]}, "month_from": "2025-01", "month_to": "2025-01"}
    assert r.b.passport.caveats[0].startswith("Клиенты менеджера считаются когортой")
    # по менеджерам (не по клиентам) фильтр остаётся фильтром: выручка M1 в B — 0
    by_mgr = compare(
        by="manager", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-03", filters={"manager": M1}
    )
    assert by_mgr.passport["cohort"] is None and by_mgr.b.total == 0


def test_churn_window_pause_and_return(db: Path, churn_window) -> None:  # type: ignore[no-untyped-def]
    """П-21 (D-56): нет покупок в B, но меньше окна до конца данных — «пауза», не отток; купил после B —
    «вернулся». Клиенты 12, 13: последняя покупка — январь, данные — по март (2 месяца без покупок)."""
    churn_window(3)
    r = compare(by="client", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-03", cohort=cohort(), db=db)
    assert (r.lost["count"], r.lost["no_purchase_in_b"], r.lost["paused_shorter_than_window"]) == (0, 2, 0 + 2)
    back = compare(by="client", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-02", db=db)
    rows = {row["client"]: row for row in back.rows}
    assert rows["client#11"]["status"] == ""  # купил через M2 в феврале
    churn_window(1)
    gone = compare(
        by="client", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-02", cohort=cohort(), db=db
    )
    st = {row["client"]: row["status"] for row in gone.rows}
    assert st["client#12"] == "ушёл" and gone.lost["count"] == 2


def test_churn_returned_after_b(db: Path, churn_window) -> None:  # type: ignore[no-untyped-def]
    """Купил после периода B — «вернулся», не отток (П-21)."""
    churn_window(1)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO sales SELECT 'R-12', line_no, '2025-03-10', '2025-03', client_id, product_id, qty, unit, price, "
        "amount, discount_pct, warehouse, status, status_class, in_revenue, manager_code, region, source, scale_note, "
        "dup_dropped, dup_amount, dup_conflict, date_dmy, qty_norm, unit_norm, price_norm, discount_norm, category, "
        "channel FROM sales WHERE client_id = 12"
    )
    conn.commit()
    conn.close()
    r = compare(by="client", a_from="2025-01", a_to="2025-01", b_from="2025-02", b_to="2025-02", cohort=cohort(), db=db)
    st = {row["client"]: row["status"] for row in r.rows}
    assert st["client#12"] == "вернулся" and st["client#13"] == "ушёл"
    assert (r.lost["count"], r.lost["returned_after_b"]) == (1, 1)
