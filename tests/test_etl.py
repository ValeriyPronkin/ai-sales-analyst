"""ETL на синтетике: правила D-9, D-20, D-21 и только чтение источника.

Значения выдуманные (город «Альфа», склад «WX»): тесты не зависят от конкретной выгрузки (D-11).
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from kp_analyst.etl.build import build, open_source_ro
from kp_analyst.etl.normalize import Dictionaries, StatusRules, norm_key, parse_date

DICTS = Dictionaries(
    regions={
        norm_key(v): c for c, vs in {"Альфа": ["Альфа", "г. Альфа", "ALFA"], "Бета": ["Бета"]}.items() for v in vs
    },
    status=StatusRules(frozenset({1, 2, 3}), frozenset({5}), frozenset({9}), empty_is_revenue=True),
)

SALES_DDL = """CREATE TABLE sales_lines (order_id TEXT, line_no INTEGER, order_date TEXT, client_id INTEGER,
  product_id INTEGER, qty REAL, unit TEXT, price REAL, amount REAL, discount_pct REAL,
  warehouse TEXT, status INTEGER, manager_code TEXT)"""
CLIENTS_DDL = """CREATE TABLE clients (client_id INTEGER, client_name TEXT, inn TEXT, channel TEXT,
  region TEXT, manager_code TEXT, segment TEXT, phone TEXT, created_at TEXT, is_active TEXT)"""

CLIENTS = [
    (1, "Клиент 1", "000", "Опт", "г. Альфа", "M1", "A", "+70000000000", "2025-01-01", "1"),
    (2, "Клиент 2", "000", "Опт", "Бета ", "M1", "A", "+70000000001", "2025-01-01", "1"),
    (3, "Клиент 3", "000", "Опт", "Гамма-нет-в-словаре", "M1", "A", "", "2025-01-01", "1"),
]


def line(order: str, n: int, date: str, client: int, amount: float, status: Any = 2) -> tuple[Any, ...]:
    return (order, n, date, client, 10, 1.0, "шт", amount, amount, 0.0, "WX", status, "M1")


def make_db(path: Path, sales: list[tuple[Any, ...]], clients: list[tuple[Any, ...]] | None = None) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(SALES_DDL)
    conn.executemany(f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})", sales)
    if clients is not None:
        conn.execute(CLIENTS_DDL)
        conn.executemany(f"INSERT INTO clients VALUES ({','.join('?' * 10)})", clients)
    conn.commit()
    conn.close()
    return path


def q(db: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def findings(db: Path) -> dict[str, int]:
    return dict(q(db, "SELECT class, SUM(rows) FROM dq_findings GROUP BY class"))


def test_parse_date_formats() -> None:
    assert parse_date("2025-03-07") == ("2025-03-07", "iso")
    assert parse_date("07.03.2025") == ("2025-03-07", "dmy")
    assert parse_date("31.02.2025") == (None, "unparsed")
    assert parse_date(None) == (None, "empty")


def test_revenue_statuses_follow_d20(tmp_path: Path) -> None:
    src = make_db(
        tmp_path / "s.db",
        [
            line("A", 1, "2025-01-10", 1, 100, 1),
            line("A", 2, "2025-01-10", 1, 200, 2),
            line("A", 3, "2025-01-10", 1, 300, 3),
            line("A", 4, "2025-01-10", 1, 400, None),
            line("B", 1, "2025-01-10", 1, 5000, 5),
            line("C", 1, "2025-01-10", 1, 9000, 9),
            line("D", 1, "2025-01-10", 1, 7000, 7),
        ],
        CLIENTS,
    )
    out = tmp_path / "clean.db"
    report = build([src], out, DICTS)
    assert report.revenue_total == 1000
    assert q(out, "SELECT revenue FROM v_revenue_month_region") == [(1000,)]
    assert findings(out)["unknown_status"] == 1  # статус 7 — находка, не выручка


def test_dates_duplicates_and_regions(tmp_path: Path) -> None:
    src = make_db(
        tmp_path / "s.db",
        [
            line("A", 1, "15.02.2025", 1, 100),
            line("A", 1, "15.02.2025", 1, 100),  # полный дубль
            line("A", 2, "2025-02-15", 2, 50),
            line("A", 2, "2025-02-15", 2, 999),  # тот же ключ, другая сумма — конфликт, остаётся первая
            line("B", 1, "2025-02-16", 3, 20),  # регион не из словаря
            line("C", 1, "2025-02-16", 42, 7),  # клиента нет в CRM
        ],
        CLIENTS,
    )
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    assert q(out, "SELECT order_date, month FROM sales WHERE order_id='A' AND line_no=1") == [("2025-02-15", "2025-02")]
    by_region = dict(q(out, "SELECT region, revenue FROM v_revenue_month_region"))
    assert by_region == {"Альфа": 100, "Бета": 50, "не определён": 27}
    f = findings(out)
    assert f["date_format"] == 2
    assert f["duplicate_exact"] == 1
    assert f["duplicate_conflict"] == 1
    assert f["unknown_value"] == 1
    assert f["client_not_in_crm"] == 1
    # D-9: сумма по регионам вместе с «не определён» = вся выручка
    assert q(out, "SELECT SUM(revenue) FROM v_revenue_month_region") == [(177,)]


def test_pii_columns_not_copied(tmp_path: Path) -> None:
    src = make_db(tmp_path / "s.db", [line("A", 1, "2025-01-10", 1, 100)], CLIENTS)
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    cols = {r[1] for r in q(out, "PRAGMA table_info(clients)")}
    assert "phone" not in cols and "inn" not in cols


def test_chunks_equal_full_export_and_overlap_not_doubled(tmp_path: Path) -> None:
    jan = [line("J", i, f"2025-01-{i + 1:02d}", 1, 10.0 * i) for i in range(1, 20)]
    feb = [line("F", i, f"2025-02-{i + 1:02d}", 2, 7.0 * i) for i in range(1, 20)]
    full = make_db(tmp_path / "full.db", jan + feb, CLIENTS)
    base = make_db(tmp_path / "base.db", jan, CLIENTS)
    # новый кусок: февраль + перекрытие на последнюю неделю января, без справочника клиентов
    chunk = make_db(tmp_path / "chunk.db", jan[-7:] + feb)

    ref, split = tmp_path / "ref.db", tmp_path / "split.db"
    build([full], ref, DICTS)
    build([base, chunk], split, DICTS)
    sql = "SELECT month, region, revenue, lines FROM v_revenue_month_region ORDER BY 1, 2"
    assert q(ref, sql) == q(split, sql)
    assert findings(split)["duplicate_exact"] == 7  # стык пойман, выручка не удвоена


def test_later_chunk_corrects_earlier(tmp_path: Path) -> None:
    old = make_db(tmp_path / "old.db", [line("A", 1, "2025-01-10", 1, 100)], CLIENTS)
    new = make_db(tmp_path / "new.db", [line("A", 1, "2025-01-10", 1, 120)])
    out = tmp_path / "clean.db"
    build([old, new], out, DICTS)
    assert q(out, "SELECT amount, source FROM sales") == [(120, "1:new.db")]
    assert findings(out)["duplicate_conflict"] == 1


def test_source_is_read_only_and_unchanged(tmp_path: Path) -> None:
    src = make_db(tmp_path / "s.db", [line("A", 1, "2025-01-10", 1, 100)], CLIENTS)
    before = hashlib.sha256(src.read_bytes()).hexdigest()
    build([src], tmp_path / "clean.db", DICTS)
    assert hashlib.sha256(src.read_bytes()).hexdigest() == before
    conn = open_source_ro(src)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM sales_lines")
    conn.close()


def test_missing_sales_table_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad.db"
    sqlite3.connect(bad).execute("CREATE TABLE x (a)").connection.close()
    with pytest.raises(ValueError, match="sales_lines"):
        build([bad], tmp_path / "clean.db", DICTS)


def test_answer_thresholds_read_from_config(tmp_path: Path) -> None:
    """П-9 и П-21: порог оговорок и окно оттока — из конфига, не умолчания в коде (13.11: не читались)."""
    from kp_analyst.etl.normalize import DEFAULT_DICTIONARIES, load_dictionaries

    text = DEFAULT_DICTIONARIES.read_text(encoding="utf-8")
    cfg = tmp_path / "d.toml"
    cfg.write_text(
        text.replace("caveat_min_share = 0.01", "caveat_min_share = 0.05").replace(
            "churn_window_months = 3", "churn_window_months = 6"
        ),
        encoding="utf-8",
    )
    d = load_dictionaries(cfg)
    assert (d.caveat_min_share, d.churn_window_months) == (0.05, 6)
