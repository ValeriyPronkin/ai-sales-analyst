"""Сравнение выручки двух периодов в одном срезе (I-14, D-37).

«Почему просели → кто ушёл → за кем»: разница по группам, вклад каждой в общее изменение, ушедшие и новые.
Все производные числа (разница, %, вклад) считает код — модель их только пересказывает (D-29).
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.metrics.query import (
    DIMENSIONS,
    MANAGER_DIMS,
    MAX_LIMIT,
    OTHER_GROUP,
    Cohort,
    QueryError,
    QueryResult,
    _check_month,
    _connect,
    _normalize_filters,
    clean_db_path,
    dates_to_months,
    manager_info,
    months_in,
    query,
    slice_where,
)

COHORT_AUTO_PREFIX = "Клиенты менеджера считаются когортой"
FORMULA = (
    "Изменение = выручка периода B − выручка периода A по тем же правилам выручки и тому же срезу. "
    "Изменения групп, падение (сумма упавших), рост (сумма выросших) и доли — в среднем за месяц периода; "
    "разница итогов (change) — только если периоды одной длины. Доля группы (share_pct) — её часть во всём "
    "падении (если упала) или во всём росте (если выросла). «Ушёл» — была выручка в A, нет в B; «новый» — "
    "наоборот; по клиентам «ушёл» — нет покупок окно месяцев (window_months) до конца данных, купил после B — "
    "вернулся, пауза короче окна — не отток. *_per_month — в среднем за месяц периода. С когортой — только "
    "клиенты, покупавшие в срезе когорты за её период; их выручка считается по всем менеджерам и складам. "
    "year_ago — период B годом раньше в том же срезе: обычное ли это изменение. seasonal — тот же переход A → B "
    "годом раньше (сезонность): про сезон говори только с этим числом против нынешнего."
)


@dataclass
class CompareResult:
    outcome: str  # ok | no_rows | no_entity
    by: str
    a: QueryResult
    b: QueryResult
    change: float | None  # разница итогов — только для периодов одной длины, иначе см. per_month
    change_pct: float | None
    rows: list[dict[str, Any]]
    lost: dict[str, Any]
    new: dict[str, Any]
    months_a: int
    months_b: int
    per_month: dict[str, Any]  # a, b, change, change_pct — в среднем за месяц
    decline: float  # сумма изменений упавших групп в среднем за месяц (≤ 0)
    growth: float  # сумма изменений выросших групп в среднем за месяц (≥ 0)
    passport: dict[str, Any] = field(default_factory=dict)
    year_ago: dict[str, Any] | None = None  # B годом раньше: итог в месяц и изменение B к нему (П-21)
    seasonal: dict[str, Any] | None = None  # тот же переход A → B годом раньше: обычная сезонность (задание 15, п.4)


def _period(month_from: str, month_to: str) -> tuple[str, str]:
    """Период сравнения: оба месяца ГГГГ-ММ или оба дня ГГГГ-ММ-ДД (неделя к неделе, задание 11, п.4)."""
    if month_from and month_to and len(month_from) == 10 and len(month_to) == 10:
        dates_to_months(month_from, month_to, None, None)  # проверка формата и порядка
        return month_from, month_to
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    if not month_from or not month_to or month_from > month_to:
        raise QueryError("период сравнения: оба месяца ГГГГ-ММ или оба дня ГГГГ-ММ-ДД, начало не позже конца")
    return month_from, month_to


def _days(d_from: str, d_to: str) -> int:
    import datetime as _dt

    return (_dt.date.fromisoformat(d_to) - _dt.date.fromisoformat(d_from)).days + 1


def _shift364(d: str) -> str:
    """Та же неделя год назад: −364 дня — те же дни недели."""
    import datetime as _dt

    return (_dt.date.fromisoformat(d) - _dt.timedelta(days=364)).isoformat()


def _pct(new: float, old: float) -> float | None:
    return round((new / old - 1) * 100, 1) if old else None


def _shift12(ym: str) -> str:
    return f"{int(ym[:4]) - 1:04d}{ym[4:]}"


def _last_purchase(db: Path, clients: list[str]) -> dict[str, str]:
    """client#ID → последний месяц выручки у этого клиента (по всей выгрузке, у любого менеджера)."""
    ids = [c.removeprefix("client#") for c in clients]
    conn = _connect(db)
    try:
        rows = conn.execute(
            "SELECT client_id, MAX(month) FROM sales WHERE in_revenue = 1 "
            f"AND client_id IN ({','.join('?' * len(ids))}) GROUP BY client_id",
            ids,
        ).fetchall()
    finally:
        conn.close()
    return {f"client#{cid}": str(m) for cid, m in rows}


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
    cohort: dict[str, Any] | None = None,
) -> CompareResult:
    if by not in DIMENSIONS or by == "month":
        raise QueryError(f"сравнение по: {', '.join(d for d in DIMENSIONS if d != 'month')}")
    a_from, a_to = _period(a_from, a_to)
    b_from, b_to = _period(b_from, b_to)
    dated = len(a_from) == 10
    if dated != (len(b_from) == 10):
        raise QueryError("периоды сравнения задаются одинаково: оба — месяцами или оба — днями")
    if dated and _days(a_from, a_to) != _days(b_from, b_to):
        raise QueryError("сравнение по дням — периоды одной длины (неделя к неделе, неполная неделя — по тем же дням)")
    limit = max(1, min(int(limit), MAX_LIMIT))
    db = db or clean_db_path()
    auto_note = None
    flt_in = _normalize_filters(filters)
    if by == "client" and not cohort and any(d in flt_in for d in MANAGER_DIMS):
        # «Её клиенты ушли» (D-50): клиенты менеджера — когорта периода A, их покупки в B — у любого менеджера.
        # Иначе после ухода менеджера «ушли» бы все, включая тех, кто перешёл к другому. Решает код, не модель.
        cohort = {"filters": {d: v for d, v in flt_in.items() if d in MANAGER_DIMS}}
        filters = {d: v for d, v in flt_in.items() if d not in MANAGER_DIMS} or None
        auto_note = (
            f"{COHORT_AUTO_PREFIX}: клиенты, покупавшие через "
            + ", ".join(v for d in MANAGER_DIMS for v in flt_in.get(d, []))
            + f" в {a_from}..{a_to}; их покупки в {b_from}..{b_to} считаются у любого менеджера — «ушёл» значит "
            "«нет покупок вообще», перешедшие к другому менеджеру не ушли."
        )
    if cohort and not (cohort.get("month_from") or cohort.get("month_to")):
        # по умолчанию когорта — из периода A
        cohort = {**cohort, "month_from": a_from[:7], "month_to": a_to[:7]}
    coh = Cohort.parse(cohort)
    if dated:
        a = query(filters=filters, date_from=a_from, date_to=a_to, db=db, cohort=coh)
        b = query(filters=filters, date_from=b_from, date_to=b_to, db=db, cohort=coh)
    else:
        a = query(filters=filters, month_from=a_from, month_to=a_to, db=db, cohort=coh)
        b = query(filters=filters, month_from=b_from, month_to=b_to, db=db, cohort=coh)
    if auto_note:
        b.passport.caveats.insert(0, auto_note)
    cov_from, cov_to = a.passport.data_coverage["month_from"], a.passport.data_coverage["month_to"]
    # месяцы периода внутри данных: «с июня по сей день» не делится на месяцы, которых в выгрузке нет
    if dated:
        ma = mb = 1  # периоды одной длины в днях: итоги сравнимы напрямую, «в месяц» = за период
    else:
        ma = months_in(max(a_from, cov_from or a_from), min(a_to, cov_to or a_to))
        mb = months_in(max(b_from, cov_from or b_from), min(b_to, cov_to or b_to))
        ma, mb = max(ma, 1), max(mb, 1)

    flt = _normalize_filters(filters)
    conn = _connect(db)
    try:
        sl = slice_where(conn, flt, None, None, coh)
        expr = DIMENSIONS[by]
        col = "s.order_date" if dated else "s.month"
        sql = (
            f"SELECT {expr} AS {by}, "
            f"COALESCE(SUM(CASE WHEN {col} BETWEEN ? AND ? THEN s.amount END), 0) AS a, "
            f"COALESCE(SUM(CASE WHEN {col} BETWEEN ? AND ? THEN s.amount END), 0) AS b "
            f"FROM sales s WHERE {sl.where_sql} AND ({col} BETWEEN ? AND ? OR {col} BETWEEN ? AND ?) "
            f"GROUP BY {expr}"
        )
        params = [a_from, a_to, b_from, b_to, *sl.params, a_from, a_to, b_from, b_to]
        groups = conn.execute(sql, params).fetchall()
        managers = manager_info(conn, {str(g[0]) for g in groups} if by in MANAGER_DIMS else set())
        for res in (a, b):
            managers.update(res.passport.managers)
    except sqlite3.Error as exc:  # pragma: no cover — SQL собран из констант
        raise QueryError(str(exc)) from exc
    finally:
        conn.close()

    same = ma == mb  # периоды одной длины: итоги сравнимы напрямую
    change = b.total - a.total
    # Падение, рост, доли, сортировка — по изменению в среднем за месяц: при разной длине периодов итоги
    # несравнимы (5 месяцев «больше» 3), при одинаковой — те же пропорции, что и по итогам.
    diffs = [(key, float(va), float(vb), float(vb) / mb - float(va) / ma) for key, va, vb in groups]
    decline = sum(d for *_x, d in diffs if d < 0)
    growth = sum(d for *_x, d in diffs if d > 0)

    def share(d: float) -> float | None:
        side = decline if d < 0 else growth
        return round(d / side * 100, 1) if d and side else None

    rows: list[dict[str, Any]] = []
    for key, va, vb, d in diffs:
        row: dict[str, Any] = {by: key, "a": round(va, 2), "b": round(vb, 2)}
        if same:
            row["change"] = round(vb - va, 2)
        row |= {
            "a_per_month": round(va / ma, 2),
            "b_per_month": round(vb / mb, 2),
            "change_per_month": round(d, 2),
            "change_pct": _pct(vb / mb, va / ma),
            "share_pct": share(d),
            "status": "ушёл" if va and not vb else ("новый" if vb and not va else ""),
        }
        rows.append(row)
    rows.sort(key=lambda r: abs(r["change_per_month"]), reverse=True)
    no_purchase_b = [r for r in rows if r["status"] == "ушёл"]
    window = load_dictionaries().churn_window_months
    if by == "client" and dated:
        # за неделю «ушёл» и «новый» не скажешь — окно оттока месяцы (D-56)
        for r in rows:
            if r["status"] == "ушёл":
                r["status"] = "нет покупок во втором периоде"
            elif r["status"] == "новый":
                r["status"] = "не покупал в первом периоде"
    elif by == "client" and no_purchase_b:
        # «Ушёл» (П-21, D-56) — нет покупок окно месяцев до конца данных; купил после B — вернулся;
        # пауза короче окна — не отток (нерегулярный покупатель)
        last_buy = _last_purchase(db, [str(r["client"]) for r in no_purchase_b])
        data_end = a.passport.data_coverage["month_to"] or b_to
        for r in no_purchase_b:
            last = last_buy.get(str(r["client"]))
            if last and last > b_to:
                r["status"] = "вернулся"
            elif last is None or months_in(last, data_end) - 1 < window:
                r["status"] = "пауза"
    lost = [r for r in rows if r["status"] == "ушёл"]
    new = [r for r in rows if r["status"] == "новый"]
    shown = rows[:limit]
    if len(rows) > limit:
        rest = rows[limit:]
        other: dict[str, Any] = {
            by: OTHER_GROUP,
            "a": round(sum(r["a"] for r in rest), 2),
            "b": round(sum(r["b"] for r in rest), 2),
        }
        if same:
            other["change"] = round(sum(r["change"] for r in rest), 2)
        other |= {
            "change_per_month": round(sum(r["change_per_month"] for r in rest), 2),
            "decline_part_per_month": round(sum(r["change_per_month"] for r in rest if r["change_per_month"] < 0), 2),
            "growth_part_per_month": round(sum(r["change_per_month"] for r in rest if r["change_per_month"] > 0), 2),
            "groups_merged": len(rest),
        }
        shown.append(other)

    year_ago = None
    ya_from, ya_to = (_shift364(b_from), _shift364(b_to)) if dated else (_shift12(b_from), _shift12(b_to))
    cov_min = a.passport.data_coverage["month_from"]
    if cov_min and ya_from[:7] >= cov_min:
        ya = (
            query(filters=filters, date_from=ya_from, date_to=ya_to, db=db, cohort=coh)
            if dated
            else query(filters=filters, month_from=ya_from, month_to=ya_to, db=db, cohort=coh)
        )
        if ya.lines:
            ya_pm = ya.total / (1 if dated else months_in(ya_from, ya_to))
            year_ago = {
                "month_from": ya_from,
                "month_to": ya_to,
                "per_month": round(ya_pm, 2),
                "b_vs_year_ago_pct": _pct(b.total / mb, ya_pm),
            }
    seasonal = None
    if not dated and cov_min and _shift12(a_from) >= cov_min and a.total and b.total:
        sa = query(filters=filters, month_from=_shift12(a_from), month_to=_shift12(a_to), db=db, cohort=coh)
        sb = query(filters=filters, month_from=_shift12(b_from), month_to=_shift12(b_to), db=db, cohort=coh)
        if sa.lines and sb.lines:
            seasonal = {
                "a": {"month_from": _shift12(a_from), "month_to": _shift12(a_to)},
                "b": {"month_from": _shift12(b_from), "month_to": _shift12(b_to)},
                "change_pct_per_month": _pct(sb.total / mb, sa.total / ma),
                "now_change_pct_per_month": _pct(b.total / mb, a.total / ma),
            }
    missing = a.outcome == "no_entity"
    outcome = "no_entity" if missing else ("no_rows" if not a.lines and not b.lines else "ok")
    passport = {
        "outcome": outcome,
        "total": round(change if same else b.total / mb - a.total / ma, 2),
        "total_per_month": not same,  # total — изменение в среднем за месяц (периоды разной длины)
        "unit": "RUB",
        "by": [by],
        "metric": "revenue_change",
        "formula": FORMULA,
        "filters": flt,
        "period": {"month_from": a_from[:7], "month_to": b_to[:7]},
        "periods": {"a": {"month_from": a_from, "month_to": a_to}, "b": {"month_from": b_from, "month_to": b_to}},
        "by_days": dated,  # периоды днями: per_month = за период целиком
        "data_coverage": a.passport.data_coverage,
        "lines": a.lines + b.lines,
        "groups": len(rows),
        "sql": sql,
        "params": params,
        "source": a.passport.source,
        "caveats": [],  # оговорки — в паспортах периодов A и B
        "returns": {},
        "estimates": [],
        "cohort": coh.as_dict() if coh else None,
        "managers": managers,
        # главная группа падения — «её/его» в следующем вопросе разговора (D-38)
        "top_decline": next(
            ({by: r[by], "share_pct": r["share_pct"]} for r in rows if r["change_per_month"] < 0), None
        ),
    }
    return CompareResult(
        outcome=outcome,
        by=by,
        a=a,
        b=b,
        change=round(change, 2) if same else None,
        change_pct=_pct(b.total / mb, a.total / ma),
        rows=shown,
        lost={
            "count": len(lost),
            "of": sum(1 for r in rows if r["a"]),
            "a": round(sum(r["a"] for r in lost), 2),
            "a_per_month": round(sum(r["a"] for r in lost) / ma, 2),
            **(
                {
                    "window_months": window,
                    "no_purchase_in_b": len(no_purchase_b),
                    "returned_after_b": sum(1 for r in no_purchase_b if r["status"] == "вернулся"),
                    "paused_shorter_than_window": sum(1 for r in no_purchase_b if r["status"] == "пауза"),
                }
                if by == "client"
                else {}
            ),
        },
        new={
            "count": len(new),
            "b": round(sum(r["b"] for r in new), 2),
            "b_per_month": round(sum(r["b"] for r in new) / mb, 2),
        },
        year_ago=year_ago,
        seasonal=seasonal,
        months_a=ma,
        months_b=mb,
        per_month={
            "a": round(a.total / ma, 2),
            "b": round(b.total / mb, 2),
            "change": round(b.total / mb - a.total / ma, 2),
            "change_pct": _pct(b.total / mb, a.total / ma),
        },
        decline=round(decline, 2),
        growth=round(growth, 2),
        passport=passport,
    )


def as_dict(result: CompareResult) -> dict[str, Any]:
    return asdict(result)
