"""Сравнение выручки двух периодов в одном срезе (I-14, D-37).

«Почему просели → кто ушёл → за кем»: разница по группам, вклад каждой в общее изменение, ушедшие и новые.
Все производные числа (разница, %, вклад) считает код — модель их только пересказывает (D-29).
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.metrics.query import (
    DIMENSIONS,
    MAX_LIMIT,
    OTHER_GROUP,
    QueryError,
    QueryResult,
    _check_month,
    _connect,
    _normalize_filters,
    clean_db_path,
    query,
    slice_where,
)

FORMULA = (
    "Изменение = выручка периода B − выручка периода A по тем же правилам выручки и тому же срезу. "
    "Падение = сумма изменений групп, которые упали; рост = сумма изменений групп, которые выросли; изменение = "
    "рост + падение. Доля группы (share_pct) — её часть во всём падении (если упала) или во всём росте (если "
    "выросла). «Ушёл» — была выручка в A, нет в B; «новый» — наоборот."
)


@dataclass
class CompareResult:
    outcome: str  # ok | no_rows | no_entity
    by: str
    a: QueryResult
    b: QueryResult
    change: float
    change_pct: float | None
    rows: list[dict[str, Any]]
    lost: dict[str, Any]
    new: dict[str, Any]
    decline: float  # сумма изменений упавших групп (≤ 0)
    growth: float  # сумма изменений выросших групп (≥ 0)
    passport: dict[str, Any] = field(default_factory=dict)


def _period(month_from: str, month_to: str) -> tuple[str, str]:
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    if not month_from or not month_to or month_from > month_to:
        raise QueryError("период сравнения: нужны оба месяца ГГГГ-ММ, начало не позже конца")
    return month_from, month_to


def _pct(new: float, old: float) -> float | None:
    return round((new / old - 1) * 100, 1) if old else None


def compare(
    *,
    by: str,
    a_from: str,
    a_to: str,
    b_from: str,
    b_to: str,
    filters: dict[str, Any] | None = None,
    limit: int = 10,
    db: Path | None = None,
) -> CompareResult:
    if by not in DIMENSIONS or by == "month":
        raise QueryError(f"сравнение по: {', '.join(d for d in DIMENSIONS if d != 'month')}")
    a_from, a_to = _period(a_from, a_to)
    b_from, b_to = _period(b_from, b_to)
    limit = max(1, min(int(limit), MAX_LIMIT))
    db = db or clean_db_path()
    a = query(filters=filters, month_from=a_from, month_to=a_to, db=db)
    b = query(filters=filters, month_from=b_from, month_to=b_to, db=db)

    flt = _normalize_filters(filters)
    conn = _connect(db)
    try:
        sl = slice_where(conn, flt, None, None)
        expr = DIMENSIONS[by]
        sql = (
            f"SELECT {expr} AS {by}, "
            "COALESCE(SUM(CASE WHEN s.month BETWEEN ? AND ? THEN s.amount END), 0) AS a, "
            "COALESCE(SUM(CASE WHEN s.month BETWEEN ? AND ? THEN s.amount END), 0) AS b "
            f"FROM sales s WHERE {sl.where_sql} AND (s.month BETWEEN ? AND ? OR s.month BETWEEN ? AND ?) "
            f"GROUP BY {expr}"
        )
        params = [a_from, a_to, b_from, b_to, *sl.params, a_from, a_to, b_from, b_to]
        groups = conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:  # pragma: no cover — SQL собран из констант
        raise QueryError(str(exc)) from exc
    finally:
        conn.close()

    change = b.total - a.total
    diffs = [(key, float(va), float(vb), float(vb) - float(va)) for key, va, vb in groups]
    decline = sum(d for *_x, d in diffs if d < 0)
    growth = sum(d for *_x, d in diffs if d > 0)

    def share(d: float) -> float | None:
        side = decline if d < 0 else growth
        return round(d / side * 100, 1) if d and side else None

    rows: list[dict[str, Any]] = []
    for key, va, vb, d in diffs:
        rows.append(
            {
                by: key,
                "a": round(va, 2),
                "b": round(vb, 2),
                "change": round(d, 2),
                "change_pct": _pct(vb, va),
                "share_pct": share(d),
                "status": "ушёл" if va and not vb else ("новый" if vb and not va else ""),
            }
        )
    rows.sort(key=lambda r: abs(r["change"]), reverse=True)
    lost = [r for r in rows if r["status"] == "ушёл"]
    new = [r for r in rows if r["status"] == "новый"]
    shown = rows[:limit]
    if len(rows) > limit:
        rest = rows[limit:]
        d_rest = sum(r["change"] for r in rest)
        shown.append(
            {
                by: OTHER_GROUP,
                "a": round(sum(r["a"] for r in rest), 2),
                "b": round(sum(r["b"] for r in rest), 2),
                "change": round(d_rest, 2),
                "decline_part": round(sum(r["change"] for r in rest if r["change"] < 0), 2),
                "growth_part": round(sum(r["change"] for r in rest if r["change"] > 0), 2),
                "groups_merged": len(rest),
            }
        )

    missing = a.outcome == "no_entity"
    outcome = "no_entity" if missing else ("no_rows" if not a.lines and not b.lines else "ok")
    passport = {
        "outcome": outcome,
        "total": round(change, 2),
        "unit": "RUB",
        "by": [by],
        "metric": "revenue_change",
        "formula": FORMULA,
        "filters": flt,
        "period": {"month_from": a_from, "month_to": b_to},
        "periods": {"a": {"month_from": a_from, "month_to": a_to}, "b": {"month_from": b_from, "month_to": b_to}},
        "data_coverage": a.passport.data_coverage,
        "lines": a.lines + b.lines,
        "groups": len(rows),
        "sql": sql,
        "params": params,
        "source": a.passport.source,
        "caveats": [],  # оговорки — в паспортах периодов A и B
        "returns": {},
        "estimates": [],
    }
    return CompareResult(
        outcome=outcome,
        by=by,
        a=a,
        b=b,
        change=round(change, 2),
        change_pct=_pct(b.total, a.total),
        rows=shown,
        lost={"count": len(lost), "a": round(sum(r["a"] for r in lost), 2)},
        new={"count": len(new), "b": round(sum(r["b"] for r in new), 2)},
        decline=round(decline, 2),
        growth=round(growth, 2),
        passport=passport,
    )


def as_dict(result: CompareResult) -> dict[str, Any]:
    return asdict(result)
