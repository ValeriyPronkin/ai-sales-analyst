"""П-25, П-26 (D-55): возвраты в разрезе, доля к выручке группы, аномалия кода причины — кодом."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS, RAW_ORDER_ID, make_source
from kp_analyst.etl.build import build
from kp_analyst.metrics.query import QueryError
from kp_analyst.metrics.returns import returns_breakdown


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Возвраты conftest: R-1 Бета 2025-01 50 ₽ (R01), R-2 Альфа 2025-02 30 ₽ (R02), R-3 — заказ не из выгрузки 7 ₽.
    Добавлен R-9: код R09 впервые в 2025-02, 120 ₽ по заказу Альфы — аномалия."""
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.execute("INSERT INTO returns VALUES ('R-9', '2025-02-25', ?, 10, 1.0, 120.0, 'R09', '')", (RAW_ORDER_ID,))
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_by_region_with_share_of_revenue(db: Path) -> None:
    r = returns_breakdown(by="region", month_from="2025-02", month_to="2025-02")
    assert (r.amount, r.count, r.revenue) == (157.0, 3, 500.0)  # 30 + 120 + 7 (не из выгрузки)
    assert r.pct_of_revenue == 31.4
    alpha = next(x for x in r.rows if x["region"] == "Альфа")
    assert (alpha["amount"], alpha["revenue"], alpha["pct_of_revenue"]) == (150.0, 300.0, 50.0)
    assert alpha["purchases_3m"] == 1300.0 and alpha["pct_of_purchases_3m"] == round(150 / 1300 * 100, 2)
    assert r.unmatched == {"count": 1, "amount": 7.0} and "не из выгрузки" in r.caveats[0]


def test_spike_findings_in_answer_only_above_threshold(db: Path) -> None:
    """Аномалии — находки детектора ETL (D-55): дороже порога ответа (П-9, 1 %) — в ответе, дешевле — нет."""
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO dq_findings VALUES ('returns_spike', 'returns.reason_code', ?, '2025-02', ?, '', 1, ?, ?)",
        [("R09", "вся компания", 120.0, "0.240000|0.000000|"), ("R02", "вся компания", 30.0, "0.006000|0.001|4.2")],
    )
    # кандидат чувствительной модели (D-62) — только в dq_report, в ответ не идёт даже при большой доле
    conn.execute(
        "INSERT INTO dq_findings VALUES ('returns_spike_candidate', 'returns.reason_code', 'R02', '2025-02', "
        "'вся компания', '', 1, 30.0, '0.500000|0.001|5.0')"
    )
    conn.commit()
    conn.close()
    r = returns_breakdown(by="reason", month_from="2025-02", month_to="2025-02")
    assert [x["reason"] for x in r.rows] == ["R09", "R02", "R03"]
    assert len(r.anomalies) == 1 and r.anomalies[0].startswith("Всплеск возвратов: код причины R09 в 2025-02")
    assert "раньше этот код не встречался" in r.anomalies[0]
    assert returns_breakdown(month_from="2025-01", month_to="2025-01").anomalies == []


def test_filters_and_outcomes(db: Path) -> None:
    r = returns_breakdown(by="manager", filters={"reason": "R09"}, month_from="2025-02", month_to="2025-02")
    assert [(x["manager"], x["amount"]) for x in r.rows] == [("manager#M7", 120.0)]
    assert returns_breakdown(filters={"region": "Гамма"}).outcome == "no_entity"
    assert returns_breakdown(month_from="2024-01", month_to="2024-12").outcome == "no_rows"
    with pytest.raises(QueryError):
        returns_breakdown(by="phone")


def test_return_attributed_to_its_product_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """07, п.6 (D-61): заказ из двух строк с разными менеджерами и складами — возврат товара 20 относится к строке
    этого товара (M8, склад WB), а не к обоим; сумма возвратов по группам любого измерения = итог среза."""
    from kp_analyst.metrics.returns import RETURN_DIMS

    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.executemany(
        "INSERT INTO sales_lines VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("MIX", 1, "2025-02-03", 1, 10, 1, "шт", 100, 100, 0, "WA", 2, "M7"),
            ("MIX", 2, "2025-02-03", 1, 20, 1, "шт", 200, 200, 0, "WB", 2, "M8"),
        ],
    )
    conn.execute("INSERT INTO returns VALUES ('R-MIX', '2025-02-20', 'MIX', 20, 1, 80.0, 'R01', '')")
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    total = returns_breakdown(month_from="2025-02", month_to="2025-02").amount
    for dim in RETURN_DIMS:
        r = returns_breakdown(by=dim, month_from="2025-02", month_to="2025-02", limit=50)
        assert round(sum(x["amount"] for x in r.rows), 2) == total, dim
    by_mgr = {
        x["manager"]: x["amount"]
        for x in returns_breakdown(by="manager", month_from="2025-02", month_to="2025-02").rows
    }
    assert by_mgr.get("manager#M8") == 80.0
    by_wh = {
        x["warehouse"]: x["amount"]
        for x in returns_breakdown(by="warehouse", month_from="2025-02", month_to="2025-02").rows
    }
    assert by_wh.get("WB") == 80.0 and by_wh.get("WA") != 80.0
