"""Возвраты в разрезе (П-25, П-26, D-55): группировка, доля к выручке группы и аномалии — всё кодом (D-29).

Возврат относится к периоду по дате возврата. Регион, клиент, менеджер, склад и канал — через его заказ (как в
`query`); категория — по товару возврата. Доля к выручке — возвраты группы / выручка той же группы за тот же
период (для клиента — «доля к его закупкам»). Возвраты на заказы не из выгрузки — отдельной строкой: их не
отнести ни к региону, ни к клиенту.

Аномалии (П-26) — находки детектора `detectors/returns_spike.py` (ETL), дороже порога ответа (П-9).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.metrics.query import (
    DIMENSIONS,
    NOT_FOUND_PREFIX,
    RETURN_EXPR,
    QueryError,
    _check_month,
    _connect,
    clean_db_path,
    dates_to_months,
    manager_info,
    prior_returns_note,
    spike_notes,
)

RETURN_DIMS = ("region", "client", "manager", "warehouse", "channel", "category", "reason", "month")
FORMULA = (
    "Возвраты — по дате возврата, в том же срезе; регион, клиент, менеджер, склад, канал — по заказу возврата, "
    "категория — по товару. Доля к выручке (pct_of_revenue) — возвраты группы / выручка той же группы за тот же "
    "период по общим правилам выручки; pct_of_purchases_3m — к закупкам группы за 3 месяца по конец периода "
    "(возвращают часто товар прошлого месяца). Доля в возвратах (share_pct) — часть "
    "группы во всех возвратах среза. Аномалии (anomalies) — всплески по коду причины из детектора ETL "
    "(норма колебаний по истории среза, D-55), только дороже порога ответа (П-9)."
)

# Выражение измерения над возвратом — колонки среза из ETL (D-61); причина — код как есть
_EXPR = {
    **{d: RETURN_EXPR[d] for d in RETURN_DIMS if d in RETURN_EXPR},
    "reason": "COALESCE(NULLIF(TRIM(r.reason_code), ''), 'пусто')",
}
# Та же группа в выручке (для доли к выручке); причины у выручки нет
_SALES_EXPR = {d: DIMENSIONS[d] for d in ("region", "client", "manager", "warehouse", "channel", "category", "month")}


@dataclass
class ReturnsResult:
    outcome: str  # ok | no_rows | no_entity
    by: str | None
    filters: dict[str, list[str]]
    period: dict[str, str | None]
    amount: float
    count: int
    revenue: float
    pct_of_revenue: float | None
    rows: list[dict[str, Any]]
    unmatched: dict[str, Any]
    anomalies: list[str]
    caveats: list[str]
    passport: dict[str, Any] = field(default_factory=dict)
    managers: dict[str, dict[str, Any]] = field(default_factory=dict)  # даты, клиенты в CRM, род (D-63)

    def payload(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("passport")
        out["formula"] = FORMULA
        return out


def _in(expr: str, values: list[str]) -> str:
    return f"{expr} IN ({','.join('?' * len(values))})"


def returns_breakdown(
    *,
    filters: dict[str, Any] | None = None,
    by: str | None = None,
    month_from: str | None = None,
    month_to: str | None = None,
    limit: int = 20,
    db: Path | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> ReturnsResult:
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    month_from, month_to = dates_to_months(date_from, date_to, month_from, month_to)
    if by is not None and by not in RETURN_DIMS:
        raise QueryError(f"возвраты по {by!r} не считаются; есть: {', '.join(RETURN_DIMS)}")
    flt: dict[str, list[str]] = {}
    for dim, v in (filters or {}).items():
        if dim not in RETURN_DIMS or dim == "month":
            raise QueryError(f"фильтр возвратов {dim!r} не поддержан; есть: {', '.join(RETURN_DIMS[:-1])}")
        flt[dim] = [str(x) for x in (v if isinstance(v, list) else [v])]
    limit = max(1, min(int(limit), 50))
    conn = _connect(db or clean_db_path())
    try:
        base = "FROM returns r"
        period_w, period_p = [], []
        if date_from:  # по дате возврата (I-16)
            period_w.append("r.return_date >= ?")
            period_p.append(date_from)
        if date_to:
            period_w.append("r.return_date <= ?")
            period_p.append(date_to)
        if month_from:
            period_w.append("r.month >= ?")
            period_p.append(month_from)
        if month_to:
            period_w.append("r.month <= ?")
            period_p.append(month_to)
        where, params = list(period_w), list(period_p)
        missing = []
        for dim, values in flt.items():
            expr = _EXPR[dim]
            known = {row[0] for row in conn.execute(f"SELECT DISTINCT {expr} {base}")}
            missing += [f"{dim}={v}" for v in values if v not in known]
            where.append(_in(expr, values))
            params += values
        w = " AND ".join(where) or "1 = 1"
        if missing:
            return ReturnsResult(
                "no_entity",
                by,
                flt,
                _period(month_from, month_to, date_from, date_to),
                0.0,
                0,
                0.0,
                None,
                [],
                {},
                [],
                [f"{NOT_FOUND_PREFIX}: {', '.join(missing)}."],
            )
        count, amount = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(r.amount), 0) {base} WHERE {w}", params).fetchone()
        un_n, un_a = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(r.amount), 0) {base} WHERE {' AND '.join(period_w) or '1 = 1'} "
            "AND r.matched IS NULL",
            period_p,
        ).fetchone()
        # выручка того же среза (кроме причины — у выручки её нет) и периода
        s_where, s_params = ["s.in_revenue = 1"], []
        if date_from:
            s_where.append("s.order_date >= ?")
            s_params.append(date_from)
        if date_to:
            s_where.append("s.order_date <= ?")
            s_params.append(date_to)
        if month_from:
            s_where.append("s.month >= ?")
            s_params.append(month_from)
        if month_to:
            s_where.append("s.month <= ?")
            s_params.append(month_to)
        for dim, values in flt.items():
            if dim in _SALES_EXPR:
                s_where.append(_in(_SALES_EXPR[dim], values))
                s_params += values
        sw = " AND ".join(s_where)
        revenue = float(
            conn.execute(f"SELECT COALESCE(SUM(s.amount), 0) FROM sales s WHERE {sw}", s_params).fetchone()[0]
        )
        rows: list[dict[str, Any]] = []
        if by:
            got = conn.execute(
                f"SELECT {_EXPR[by]} AS g, COUNT(*), SUM(r.amount) {base} WHERE {w} GROUP BY g ORDER BY 3 DESC",
                params,
            ).fetchall()
            rev_by: dict[Any, float] = {}
            rev_3m: dict[Any, float] = {}
            if by in _SALES_EXPR:
                rev_by = {
                    g: float(a)
                    for g, a in conn.execute(
                        f"SELECT {_SALES_EXPR[by]} AS g, SUM(s.amount) FROM sales s WHERE {sw} GROUP BY g", s_params
                    )
                }
                if month_to and by != "month":
                    # закупки группы за 3 месяца по конец периода: возвращают часто товар прошлого месяца
                    w3 = ["s.in_revenue = 1", "s.month BETWEEN ? AND ?"]
                    p3: list[Any] = [_shift(month_to, -2), month_to]
                    for dim, values in flt.items():
                        if dim in _SALES_EXPR:
                            w3.append(_in(_SALES_EXPR[dim], values))
                            p3 += values
                    rev_3m = {
                        g: float(a)
                        for g, a in conn.execute(
                            f"SELECT {_SALES_EXPR[by]} AS g, SUM(s.amount) FROM sales s WHERE {' AND '.join(w3)} "
                            "GROUP BY g",
                            p3,
                        )
                    }
            for g, n, a in got[:limit]:
                rev = rev_by.get(g)
                rows.append(
                    {
                        by: g,
                        "amount": round(float(a), 2),
                        "count": int(n),
                        "share_pct": round(float(a) / amount * 100, 1) if amount else None,
                        **(
                            {
                                "revenue": round(rev or 0.0, 2),
                                "pct_of_revenue": round(float(a) / rev * 100, 2) if rev else None,
                                **(
                                    {
                                        "purchases_3m": round(rev_3m.get(g, 0.0), 2),
                                        "pct_of_purchases_3m": round(float(a) / rev_3m[g] * 100, 2)
                                        if rev_3m.get(g)
                                        else None,
                                    }
                                    if rev_3m
                                    else {}
                                ),
                            }
                            if by in _SALES_EXPR
                            else {}
                        ),
                    }
                )
            if len(got) > limit:
                rest = got[limit:]
                rows.append(
                    {
                        by: "прочие",
                        "groups": len(rest),
                        "amount": round(sum(float(a) for *_x, a in rest), 2),
                        "count": sum(int(n) for _g, n, _a in rest),
                    }
                )
        region_one = flt["region"][0] if set(flt) <= {"region", "reason"} and len(flt.get("region", [])) == 1 else None
        anomalies = (
            spike_notes(conn, region_one, month_from, month_to, load_dictionaries().caveat_min_share)
            if set(flt) <= {"region", "reason"}
            else []
        )
        if by == "reason":
            # крупнейшие причины: кто возвращает и к каким отгрузкам — сразу, если причина — аномалия (задание 13, п.5)
            orders = "(SELECT order_id, MIN(order_date) AS od FROM sales GROUP BY order_id)"
            for row in rows[:3]:
                code = row.get("reason")
                if not code or code in ("пусто", "прочие"):
                    continue
                cw = f"{w} AND {_EXPR['reason']} = ?"
                cp = [*params, code]
                first_seen = conn.execute(
                    "SELECT MIN(return_date), COUNT(*) FROM returns WHERE reason_code = ?", (code,)
                ).fetchone()
                od_from, od_to = conn.execute(
                    f"SELECT MIN(o.od), MAX(o.od) FROM returns r JOIN {orders} o ON o.order_id = r.order_id WHERE {cw}",
                    cp,
                ).fetchone()
                top_clients = [
                    {"client": c, "region": reg, "amount": round(float(a), 2)}
                    for c, reg, a in conn.execute(
                        f"SELECT {_EXPR['client']} AS c, MAX(r.region), SUM(r.amount) {base} WHERE {cw} "
                        "AND r.client_id IS NOT NULL GROUP BY c ORDER BY 3 DESC LIMIT 2",
                        cp,
                    )
                ]
                comment = conn.execute(
                    "SELECT TRIM(comment), COUNT(*) FROM returns WHERE reason_code = ? AND TRIM(COALESCE(comment, '')) "
                    "<> '' GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
                    (code,),
                ).fetchone()
                row["detail"] = {
                    "first_seen": first_seen[0],
                    "returns_ever": int(first_seen[1]),
                    "shipments_from": od_from,
                    "shipments_to": od_to,
                    "top_clients": top_clients,
                    **(
                        {"comment_in_export": comment[0]}
                        if comment and comment[1] >= 0.9 * first_seen[1] and len(comment[0]) <= 60
                        else {}
                    ),
                }
        managers = (
            manager_info(conn, {str(r.get("manager")) for r in rows} | set(flt.get("manager", [])))
            if by == "manager" or "manager" in flt
            else {}
        )
    finally:
        conn.close()
    caveats = []
    conn = _connect(db or clean_db_path())
    try:
        note = prior_returns_note(conn, flt, date_from or month_from, month_to, date_to, revenue)
    finally:
        conn.close()
    if un_n:
        caveats.append(
            f"Возвраты за период на заказы не из выгрузки: {un_n} на {_rub(un_a)} ₽ — к региону, клиенту и "
            "менеджеру их не отнести; в разбивку по ним не вошли."
        )
    if note:
        caveats.append(note)
    pct = round(float(amount) / revenue * 100, 2) if revenue else None
    passport = {
        "metric": "returns",
        "formula": FORMULA,
        "filters": flt,
        "by": [by] if by else [],
        "period": _period(month_from, month_to, date_from, date_to),
        "total": round(float(amount), 2),
        "caveats": caveats + anomalies,
        "outcome": "ok" if count else "no_rows",
    }
    return ReturnsResult(
        "ok" if count else "no_rows",
        by,
        flt,
        _period(month_from, month_to, date_from, date_to),
        round(float(amount), 2),
        int(count),
        round(revenue, 2),
        pct,
        rows,
        {"count": int(un_n), "amount": round(float(un_a), 2)},
        anomalies,
        caveats,
        passport,
        managers,
    )


def _period(mf: str | None, mt: str | None, df: str | None, dt_: str | None) -> dict[str, str | None]:
    out: dict[str, str | None] = {"month_from": mf, "month_to": mt}
    if df:
        out["date_from"] = df
    if dt_:
        out["date_to"] = dt_
    return out


def _shift(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1 + n
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def _rub(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ")
