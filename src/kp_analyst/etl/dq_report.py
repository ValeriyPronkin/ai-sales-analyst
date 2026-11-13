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
from kp_analyst.etl.normalize import load_dictionaries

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


@dataclass(frozen=True)
class SpikeItem:
    slice: str
    code: str
    month: str
    rows: int
    amount: float
    share: float  # доля выручки среза за месяц
    norm: float
    z: float | None
    in_answer: bool  # дороже порога ответа (П-9) — называется в ответе; нет — только здесь
    candidate: bool = False  # только линейная (чувствительная) модель — «кандидат, проверить» (D-62)


def spikes(db: Path = DEFAULT_OUT, min_share: float | None = None) -> list[SpikeItem]:
    """Всплески возвратов (П-26, D-55): все находки детектора, в том числе ниже порога ответа."""
    threshold = load_dictionaries().caveat_min_share if min_share is None else min_share
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT warehouse, value, period, rows, amount, note, class FROM dq_findings "
            "WHERE class IN ('returns_spike', 'returns_spike_candidate')"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for sl, code, month, n, amount, note, cls in rows:
        share_s, norm_s, z_s = [*str(note).split("|"), "", "", ""][:3]
        share = float(share_s or 0)
        out.append(
            SpikeItem(
                str(sl),
                str(code),
                str(month),
                int(n),
                float(amount),
                share,
                float(norm_s or 0),
                float(z_s) if z_s else None,
                share >= threshold and cls == "returns_spike",
                cls == "returns_spike_candidate",
            )
        )
    return sorted(out, key=lambda x: -x.share)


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
    found = spikes(args.db)
    if found:
        print(
            f"\nВсплески возвратов по коду причины ({sum(x.in_answer for x in found)} из {len(found)} — в ответах, "
            f"{sum(x.candidate for x in found)} — кандидаты, проверить):"
        )
    for sp in found:
        z = "код раньше не встречался" if sp.z is None else f"z = {sp.z:g}"
        where = (
            "кандидат (чувствительная модель), проверить"
            if sp.candidate
            else ("в ответе" if sp.in_answer else "ниже порога ответа")
        )
        print(
            f"- {sp.slice} · {sp.code} · {sp.month}: {sp.rows} возвратов, "
            + f"{sp.amount:,.0f} ₽".replace(",", " ")
            + f" — {sp.share * 100:.2f} % выручки среза (норма {sp.norm * 100:.2f} %, {z}); {where}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
