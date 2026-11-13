"""I-01: дубли по ключу строки. Мутатор вставляет дубли в случайный день и склад (D-11): найдено с датой и складом,
выручка не меняется; кусок с перекрытием в неделю не удваивает выручку (D-21)."""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import DICTS
from kp_analyst.etl.build import build
from test_gaps import day
from test_scale import DAYS, WAREHOUSES, make_export

REVENUE_SQL = "SELECT month, region, ROUND(revenue, 2), lines FROM v_revenue_month_region ORDER BY 1, 2"


def q(db: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def dup_findings(db: Path, cls: str) -> list[tuple[Any, ...]]:
    return q(
        db,
        f"SELECT value, period, warehouse, rows, ROUND(amount, 2) FROM dq_findings WHERE class = '{cls}' ORDER BY 1",
    )


def mutate(path: Path, rnd: random.Random, *, conflict: bool) -> tuple[str, str, int, float]:
    """Мутатор: случайный склад и день, 1–5 строк этого дня ещё раз — копией или с другой суммой (конфликт)."""
    wh, d = rnd.choice(WAREHOUSES), day(rnd.randrange(DAYS))
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT * FROM sales_lines WHERE warehouse = ? AND order_date = ?", (wh, d)).fetchall()
    picked = rnd.sample(rows, rnd.randint(1, min(5, len(rows))))
    copies = [(*r[:8], round(r[8] * 1.5, 2) if conflict else r[8], *r[9:]) for r in picked]
    conn.executemany(f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})", copies)
    conn.commit()
    conn.close()
    return wh, d, len(copies), round(sum(c[8] for c in copies), 2)


@pytest.mark.parametrize("seed", range(8), ids=lambda s: f"seed={s}")
def test_mutated_exact_duplicates_found_and_revenue_unchanged(tmp_path: Path, seed: int) -> None:
    clean_src, dirty_src = tmp_path / "clean_src.db", tmp_path / "dirty_src.db"
    make_export(clean_src, seed)
    make_export(dirty_src, seed)
    wh, d, n, amount = mutate(dirty_src, random.Random(seed), conflict=False)
    build([clean_src], tmp_path / "ref.db", DICTS)
    build([dirty_src], tmp_path / "out.db", DICTS)

    assert dup_findings(tmp_path / "out.db", "duplicate_exact") == [(d, d[:7], wh, n, amount)]
    assert q(tmp_path / "ref.db", REVENUE_SQL) == q(tmp_path / "out.db", REVENUE_SQL)
    assert dup_findings(tmp_path / "ref.db", "duplicate_exact") == []  # на чистой выгрузке ложных нет


@pytest.mark.parametrize("seed", range(4), ids=lambda s: f"seed={s}")
def test_mutated_key_conflict_found_first_line_kept(tmp_path: Path, seed: int) -> None:
    clean_src, dirty_src = tmp_path / "clean_src.db", tmp_path / "dirty_src.db"
    make_export(clean_src, seed)
    make_export(dirty_src, seed)
    wh, d, n, amount = mutate(dirty_src, random.Random(seed), conflict=True)
    build([clean_src], tmp_path / "ref.db", DICTS)
    build([dirty_src], tmp_path / "out.db", DICTS)

    assert dup_findings(tmp_path / "out.db", "duplicate_conflict") == [(d, d[:7], wh, n, amount)]
    # в одном куске остаётся первая строка — выручка как без мутации
    assert q(tmp_path / "ref.db", REVENUE_SQL) == q(tmp_path / "out.db", REVENUE_SQL)


@pytest.mark.parametrize("seed", range(4), ids=lambda s: f"seed={s}")
def test_chunks_overlapping_a_week_do_not_double_revenue(tmp_path: Path, seed: int) -> None:
    """Новый кусок выгрузки начинается на неделю раньше конца старого — в случайном месте (D-21)."""
    lines = make_export(tmp_path / "full.db", seed)
    cut = random.Random(seed).randrange(10, DAYS - 10)
    overlap = {day(i) for i in range(cut - 7, cut)}

    def chunk(name: str, keep: Any) -> Path:
        path = tmp_path / name
        conn = sqlite3.connect(tmp_path / "full.db")
        conn.execute(f"VACUUM INTO '{path}'")
        conn.close()
        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM sales_lines")
        conn.executemany(f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})", [r for r in lines if keep(r[2])])
        conn.commit()
        conn.close()
        return path

    old = chunk("old.db", lambda d: d < day(cut))
    new = chunk("new.db", lambda d: d >= day(cut - 7))
    build([tmp_path / "full.db"], tmp_path / "ref.db", DICTS)
    build([old, new], tmp_path / "split.db", DICTS)

    assert q(tmp_path / "ref.db", REVENUE_SQL) == q(tmp_path / "split.db", REVENUE_SQL)
    found = dup_findings(tmp_path / "split.db", "duplicate_exact")
    assert {f[0] for f in found} == overlap
    assert sum(f[3] for f in found) == sum(1 for r in lines if r[2] in overlap)
