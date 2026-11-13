"""Отчёт о незнакомых и висячих значениях (I-05, D-7): что, сколько строк, на сколько ₽, доля выручки, подсказка.

    uv run python -m kp_analyst.etl.dq_report [--db build/clean.db]

Читает только находки `dq_findings` и итог выручки из clean.db — строк данных в отчёте нет.
"""

from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from kp_analyst.etl.build import DEFAULT_OUT

CLASSES = {
    "unknown_value": "значение не из словаря",
    "unknown_code": "код вне справочника",
    "empty_code": "пустой код",
    "client_not_in_crm": "клиента нет в CRM",
}


@dataclass(frozen=True)
class Item:
    cls: str
    field: str
    value: str
    rows: int
    amount: float
    share_pct: float
    hint: str


def report(db: Path = DEFAULT_OUT) -> list[Item]:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        (total,) = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM sales WHERE in_revenue = 1").fetchone()
        rows = conn.execute(
            f"SELECT class, field, COALESCE(value, ''), SUM(rows), SUM(amount), COALESCE(MAX(note), '') "
            f"FROM dq_findings WHERE class IN ({','.join('?' * len(CLASSES))}) "
            "GROUP BY class, field, value ORDER BY SUM(amount) DESC, SUM(rows) DESC",
            list(CLASSES),
        ).fetchall()
    finally:
        conn.close()
    return [
        Item(cls, fld, val, int(n), round(amt, 2), round(amt / total * 100, 3) if total else 0.0, note)
        for cls, fld, val, n, amt, note in rows
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    items = report(args.db)
    if not items:
        print("Незнакомых и висячих значений нет.")
    for it in items:
        what = f"{CLASSES[it.cls]} · {it.field}" + (f" = «{it.value}»" if it.value else "")
        money = f"{it.amount:,.0f} ₽ ({it.share_pct:.2f} % выручки)".replace(",", " ") if it.amount else "без выручки"
        print(f"- {what}: {it.rows} строк, {money}" + (f" — {it.hint}" if it.hint else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
