"""I-04: формат даты, единицы, доли скидки. Мутатор меняет формат у случайного склада с случайного дня (D-11):
найдено и нормализовано, выручка не меняется."""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import DICTS
from kp_analyst.detectors.units import normalize_discounts, normalize_units
from kp_analyst.etl.build import build
from test_gaps import day
from test_scale import DAYS, WAREHOUSES, make_export

REVENUE_SQL = "SELECT month, region, ROUND(revenue, 2), lines FROM v_revenue_month_region ORDER BY 1, 2"
GRAM_PRODUCT = 16  # make_export: товар в «кг» по каталогу


def q(db: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def run(db: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(db)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def export(path: Path, seed: int) -> None:
    """Чистая выгрузка: весовой товар — в единице каталога, скидка — в процентах у половины строк."""
    make_export(path, seed)
    run(
        path,
        "UPDATE sales_lines SET unit = 'кг', qty = qty / 1000.0, price = price * 1000 WHERE product_id = ?",
        (GRAM_PRODUCT,),
    )
    # скидки — от seed, а не от RANDOM() SQLite: иначе данные теста разные в каждом прогоне
    rnd = random.Random(seed)
    conn = sqlite3.connect(path)
    rowids = [r[0] for r in conn.execute("SELECT rowid FROM sales_lines ORDER BY rowid")]
    conn.executemany(
        "UPDATE sales_lines SET discount_pct = ? WHERE rowid = ?",
        [(rnd.randint(1, 15), rid) for rid in rowids if rnd.random() < 0.5],
    )
    conn.commit()
    conn.close()


def mutation(rnd: random.Random) -> tuple[str, str]:
    """Случайный склад и день, с которого он пишет по-другому (не в последние 5 дней)."""
    return rnd.choice(WAREHOUSES), day(rnd.randrange(DAYS - 5))


def pair(tmp_path: Path, seed: int) -> tuple[Path, Path]:
    clean, dirty = tmp_path / "clean_src.db", tmp_path / "dirty_src.db"
    export(clean, seed)
    conn = sqlite3.connect(clean)
    conn.execute(f"VACUUM INTO '{dirty}'")
    conn.close()
    return clean, dirty


def findings(db: Path, cls: str) -> list[tuple[Any, ...]]:
    return q(db, "SELECT warehouse, value, note, rows FROM dq_findings WHERE class = ? ORDER BY period", (cls,))


@pytest.mark.parametrize("seed", range(5), ids=lambda s: f"seed={s}")
def test_mutated_date_format_found_and_iso(tmp_path: Path, seed: int) -> None:
    clean, dirty = pair(tmp_path, seed)
    wh, start = mutation(random.Random(seed))
    run(
        dirty,
        "UPDATE sales_lines SET order_date = substr(order_date, 9, 2) || '.' || substr(order_date, 6, 2) || '.' "
        "|| substr(order_date, 1, 4) WHERE warehouse = ? AND order_date >= ?",
        (wh, start),
    )
    n = q(dirty, "SELECT COUNT(*) FROM sales_lines WHERE order_date LIKE '__.__.____'")[0][0]
    build([clean], tmp_path / "ref.db", DICTS)
    build([dirty], tmp_path / "out.db", DICTS)
    found = q(tmp_path / "out.db", "SELECT DISTINCT warehouse, SUM(rows) FROM dq_findings WHERE class = 'date_format'")
    assert found == [(wh, n)]
    assert q(tmp_path / "out.db", "SELECT COUNT(*) FROM sales WHERE order_date NOT LIKE '____-__-__'") == [(0,)]
    assert q(tmp_path / "ref.db", REVENUE_SQL) == q(tmp_path / "out.db", REVENUE_SQL)


@pytest.mark.parametrize("seed", range(5), ids=lambda s: f"seed={s}")
def test_mutated_grams_converted_to_catalog_unit(tmp_path: Path, seed: int) -> None:
    clean, dirty = pair(tmp_path, seed)
    wh, start = mutation(random.Random(seed))
    run(
        dirty,
        "UPDATE sales_lines SET unit = 'г', qty = qty * 1000, price = price / 1000.0 "
        "WHERE product_id = ? AND warehouse = ? AND order_date >= ?",
        (GRAM_PRODUCT, wh, start),
    )
    build([clean], tmp_path / "ref.db", DICTS)
    build([dirty], tmp_path / "out.db", DICTS)
    found = findings(tmp_path / "out.db", "unit_converted")
    assert {f[0] for f in found} == {wh} and min(f[2][:10] for f in found) >= start
    assert all(f[1] == "г→кг ×0.001" for f in found)
    norm = "SELECT order_id, unit_norm, ROUND(qty_norm, 6), ROUND(price_norm, 2), amount FROM sales ORDER BY 1"
    assert q(tmp_path / "ref.db", norm) == q(tmp_path / "out.db", norm)  # вернулись к единице каталога
    assert q(tmp_path / "ref.db", REVENUE_SQL) == q(tmp_path / "out.db", REVENUE_SQL)
    assert findings(tmp_path / "ref.db", "unit_converted") == []  # на чистой ложных нет
    assert q(tmp_path / "out.db", "SELECT COUNT(*) FROM sales WHERE unit = 'уп' AND unit_norm <> 'уп'") == [(0,)]


@pytest.mark.parametrize("seed", range(5), ids=lambda s: f"seed={s}")
def test_mutated_discount_fraction_found_and_scaled(tmp_path: Path, seed: int) -> None:
    clean, dirty = pair(tmp_path, seed)
    wh, start = mutation(random.Random(seed))
    run(
        dirty,
        "UPDATE sales_lines SET discount_pct = discount_pct / 100.0 WHERE warehouse = ? AND order_date >= ?",
        (wh, start),
    )
    build([clean], tmp_path / "ref.db", DICTS)
    build([dirty], tmp_path / "out.db", DICTS)
    found = findings(tmp_path / "out.db", "discount_fraction")
    assert {f[0] for f in found} == {wh} and min(f[2][:10] for f in found) == start
    disc = "SELECT order_id, ROUND(discount_norm, 6) FROM sales ORDER BY 1"
    assert q(tmp_path / "ref.db", disc) == q(tmp_path / "out.db", disc)
    assert q(tmp_path / "ref.db", REVENUE_SQL) == q(tmp_path / "out.db", REVENUE_SQL)
    assert findings(tmp_path / "ref.db", "discount_fraction") == []


def test_pack_units_are_not_converted() -> None:
    """Фасовка (×12 к прайсу) — не степень десяти: не единица измерения, не трогаем."""
    lines = [
        {
            "product_id": 1,
            "unit": "уп",
            "qty": 2,
            "price": 1200.0,
            "warehouse": "X",
            "month": "2025-01",
            "order_date": "2025-01-01",
            "amount": 2400.0,
        }
    ]
    assert normalize_units(lines, {1: ("шт", 100.0)}) == []
    assert lines[0]["unit_norm"] == "уп" and lines[0]["qty_norm"] == 2


def test_sparse_day_follows_neighbours_and_all_fractions_left_alone() -> None:
    def rec(d: str, disc: float) -> dict[str, Any]:
        return {"warehouse": "X", "order_date": d, "month": d[:7], "discount_pct": disc, "amount": 1.0}

    pct = [rec("2025-01-01", 5.0) for _ in range(20)]
    lines = pct + [rec(d, 0.05) for d in ("2025-02-01",) * 5 + ("2025-02-02",) + ("2025-02-03",) * 5]
    normalize_discounts(lines)
    assert all(r["discount_norm"] == 5.0 for r in lines)  # одиночный день между «долями» — тоже доля
    only_fractions = [rec("2025-01-01", 0.05) for _ in range(10)]
    assert normalize_discounts(only_fractions) == []  # сравнивать не с чем — не меняем


def test_switch_day_with_few_lines_decided_by_own_values() -> None:
    """День переключения на доли с 1 строкой: сосед до — проценты, после — доли → решает сам день (CI 13.11)."""
    recs: list[dict[str, Any]] = []
    for d, vals in (
        ("2025-03-01", [5, 7, 10, 3]),
        ("2025-03-02", [4, 6, 8]),
        ("2025-03-03", [0.05]),
        ("2025-03-04", [0.04, 0.06, 0.1]),
        ("2025-03-05", [0.07, 0.03, 0.05]),
    ):
        recs += [{"warehouse": "W", "order_date": d, "month": d[:7], "discount_pct": v, "amount": 1.0} for v in vals]
    (ev,) = normalize_discounts(recs)
    assert (ev.first, ev.lines) == ("2025-03-03", 7)
    assert [r["discount_norm"] for r in recs if r["order_date"] == "2025-03-03"] == [5.0]


def test_synthetic_export_is_deterministic(tmp_path: Path) -> None:
    """Одинаковый seed — одинаковая выгрузка: упавший `[seed=N]` воспроизводится повтором (CI 13.11)."""
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    export(a, 3)
    export(b, 3)
    dump = "SELECT * FROM sales_lines ORDER BY rowid"
    assert q(a, dump) == q(b, dump)
