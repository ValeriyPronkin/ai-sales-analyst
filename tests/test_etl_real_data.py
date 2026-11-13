"""Сверка clean.db с независимым SQL по источнику заказчика (S2: «выручка города за месяц = ручной SQL»).

Независимый SQL не использует код ETL: дедуп через DISTINCT, дату — через substr, регион — через
варианты написания из того же конфига-словаря. Совпасть должны все пары «месяц × регион».
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kp_analyst.etl.build import DEFAULT_SOURCE, build, open_source_ro
from kp_analyst.etl.normalize import load_dictionaries

pytestmark = pytest.mark.skipif(not DEFAULT_SOURCE.exists(), reason="нет выгрузки task/data/sales.db")


def test_revenue_by_month_region_matches_independent_sql(tmp_path: Path) -> None:
    dicts = load_dictionaries()
    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, dicts)

    src = open_source_ro(DEFAULT_SOURCE)
    raw_regions = [r[0] for r in src.execute("SELECT DISTINCT region FROM clients WHERE region IS NOT NULL")]
    mapping = {raw: dicts.region(raw) for raw in raw_regions}
    statuses = sorted(dicts.status.shipped)
    expected: dict[tuple[str, str], float] = {}
    sql = f"""
        WITH d AS (SELECT DISTINCT order_id, line_no, order_date, client_id, product_id, qty, unit, price,
                          amount, discount_pct, warehouse, status, manager_code FROM sales_lines)
        SELECT CASE WHEN order_date LIKE '__.__.____'
                    THEN substr(order_date, 7, 4) || '-' || substr(order_date, 4, 2)
                    ELSE substr(order_date, 1, 7) END AS m,
               c.region, SUM(d.amount)
        FROM d LEFT JOIN clients c USING (client_id)
        WHERE d.status IS NULL OR d.status IN ({",".join("?" * len(statuses))})
        GROUP BY 1, 2
    """
    for month, raw_region, amount in src.execute(sql, statuses):
        region = mapping.get(raw_region) or "не определён"
        expected[(month, region)] = expected.get((month, region), 0.0) + amount
    src.close()

    conn = sqlite3.connect(out)
    actual = {
        (m, r): v for m, r, v in conn.execute("SELECT month, region, revenue FROM v_revenue_month_region")
    }
    conn.close()
    assert actual.keys() == expected.keys()
    for key, value in expected.items():
        assert actual[key] == pytest.approx(value, abs=0.01), key
