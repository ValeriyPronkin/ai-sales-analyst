"""П-16 (D-59): тоннаж расчётный — из справочного веса; единицы и порог граммов — из конфига."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS, make_source
from kp_analyst.etl.build import build
from kp_analyst.metrics.tonnage import tonnage


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Товары: 10 — 2 кг/шт; 11 — «500» (граммы) на шт; 12 — продаётся в кг; 13 — без веса. Строки марта:
    10 × 3 шт = 6 кг; 10 × 2 уп по 4 шт = 16 кг; 11 × 4 шт = 2 кг; 12 × 1500 г = 1,5 кг; 13 — без веса (99 ₽)."""
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.executescript(
        """
        CREATE TABLE products (product_id INTEGER PRIMARY KEY, article TEXT, name TEXT, category TEXT, brand TEXT,
          unit TEXT, weight REAL, pack_qty INTEGER, base_price REAL, is_active INTEGER);
        INSERT INTO products VALUES (10, 'A', 'Мешок', 'К', 'Б', 'шт', 2.0, 4, 100, 1);
        INSERT INTO products VALUES (11, 'B', 'Пачка', 'К', 'Б', 'шт', 500, 10, 50, 1);
        INSERT INTO products VALUES (12, 'C', 'Развес', 'К', 'Б', 'кг', 1.0, 1, 300, 1);
        INSERT INTO products VALUES (13, 'D', 'Без веса', 'К', 'Б', 'шт', NULL, 1, 99, 1);
        INSERT INTO sales_lines VALUES ('T-1', 1, '2025-03-10', 1, 10, 3, 'шт', 100, 300, 0, 'WX', 2, 'M7');
        INSERT INTO sales_lines VALUES ('T-2', 1, '2025-03-10', 1, 10, 2, 'уп', 400, 800, 0, 'WX', 2, 'M7');
        INSERT INTO sales_lines VALUES ('T-3', 1, '2025-03-10', 2, 11, 4, 'шт', 50, 200, 0, 'WX', 2, 'M7');
        INSERT INTO sales_lines VALUES ('T-4', 1, '2025-03-10', 2, 12, 1500, 'г', 0.3, 450, 0, 'WX', 2, 'M7');
        INSERT INTO sales_lines VALUES ('T-5', 1, '2025-03-10', 2, 13, 1, 'шт', 99, 99, 0, 'WX', 2, 'M7');
        """
    )
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_tonnage_units_grams_packs_missing(db: Path) -> None:
    r = tonnage(month_from="2025-03", month_to="2025-03")
    assert r.tonnes == pytest.approx((6 + 16 + 2 + 1.5) / 1000, abs=0.001)  # тонны — до кг
    assert r.no_weight == {"lines": 1, "amount": 99.0} and "99 ₽" in r.caveats[0] and "расчётный" in r.caveats[0]
    by = tonnage(by="region", month_from="2025-03", month_to="2025-03")
    got = {x["region"]: x["tonnes"] for x in by.rows}
    assert got["Альфа"] == pytest.approx(0.022, abs=0.001) and got["Бета"] == pytest.approx(0.0035, abs=0.001)
    assert tonnage(filters={"region": "Гамма"}).outcome == "no_entity"
