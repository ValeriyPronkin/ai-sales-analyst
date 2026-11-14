"""План-факт (I-06, I-09): выполнение плана по регионам за период. Все производные числа считает код (D-29).

План — таблица `plan` в clean.db (сумма уже в рублях, действующая версия ячейки — последняя). Факт — выручка
по правилам D-20 из `query()`, с её оговорками (пропуски, масштаб, дубли). Сравниваются только месяцы, за
которые есть план. Если в периоде у плана несколько версий, выполнение считается и по каждой версии целиком —
модель может назвать обе, но не может их сложить.
"""

from __future__ import annotations

import calendar
import datetime as dt
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.etl.plan import version_key
from kp_analyst.metrics.query import (
    NOT_FOUND_PREFIX,
    QueryError,
    _check_date,
    _check_month,
    _connect,
    clean_db_path,
    query,
)

PLAN_DIMS: tuple[str, ...] = ("region", "category")
FORMULA = (
    "Выполнение = факт / план × 100 %. Факт — выручка по тем же правилам, что и везде, за месяцы, на которые "
    "есть план. План — из файла плана, сумма переведена в рубли по единице из заголовка файла; если у месяца "
    "несколько версий плана, действует последняя по номеру версии, остальные показаны отдельно (versions). "
    "Версии не складываются."
)
FORECAST_FORMULA = (
    "План к дате: факт с 1-го числа месяца по дату (последний день данных, если он раньше) против плана всего месяца. "
    "Прогноз при текущем темпе = факт к дате ÷ прошедшие календарные дни × дней в месяце; «успеваем» — прогноз не "
    "ниже плана."
)


@dataclass
class PlanFactResult:
    outcome: str  # ok | no_plan | no_entity | no_rows
    by: str | None
    period: dict[str, str | None]
    plan: float
    fact: float
    pct: float | None
    rows: list[dict[str, Any]]
    versions: list[dict[str, Any]]
    plan_months: list[str]
    plan_coverage: dict[str, str | None]
    caveats: list[str]
    filters: dict[str, list[str]]
    passport: dict[str, Any] = field(default_factory=dict)
    assumption: str | None = None  # П-8: плана за период нет — взят тот же период ближайшего года с планом

    def payload(self) -> dict[str, Any]:
        """Что уходит в LLM. Комментарий версии — свободный текст из файла заказчика: только в паспорте человеку."""
        out = asdict(self)
        out.pop("passport")
        out["versions"] = [{k: v for k, v in x.items() if k != "comment"} for x in out["versions"]]
        out["formula"] = FORMULA
        return out


def _pct(fact: float, plan: float) -> float | None:
    return round(fact / plan * 100, 1) if plan else None


def _plan_where(flt: dict[str, list[str]], months: list[str]) -> tuple[str, list[Any]]:
    where, params = [f"month IN ({','.join('?' * len(months))})"], list(months)
    for dim, values in flt.items():
        where.append(f"{dim} IN ({','.join('?' * len(values))})")
        params.extend(values)
    return " AND ".join(where), params


def plan_fact(
    *,
    filters: dict[str, Any] | None = None,
    by: str | None = "region",
    month_from: str | None = None,
    month_to: str | None = None,
    db: Path | None = None,
    date_to: str | None = None,
) -> PlanFactResult:
    _check_date(date_to, "date_to")
    if date_to:  # план месяца к дате (I-16): месяц — тот, в который попадает дата
        month_from = month_to = date_to[:7]
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    if by is not None and by not in PLAN_DIMS:
        raise QueryError(
            f"плана в разрезе {by!r} нет: план задан только по регионам и категориям ({', '.join(PLAN_DIMS)}); "
            "изменение по этому разрезу можно показать только к прошлому периоду"
        )
    flt: dict[str, list[str]] = {}
    for dim, v in (filters or {}).items():
        if dim not in PLAN_DIMS:
            raise QueryError(f"фильтр плана {dim!r} не поддержан; есть: {', '.join(PLAN_DIMS)}")
        flt[dim] = [str(x) for x in (v if isinstance(v, list) else [v])]
    path = db or clean_db_path()
    conn = _connect(path)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'plan'").fetchone():
            raise QueryError("в clean.db нет плана: пересоберите `make build`")
        cov = conn.execute("SELECT MIN(month), MAX(month) FROM plan").fetchone()
        plan_coverage = {"month_from": cov[0], "month_to": cov[1]}
        months = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT month FROM plan WHERE month >= ? AND month <= ? ORDER BY month",
                (month_from or "0000-00", month_to or "9999-99"),
            )
        ]
        known = {
            d: [r[0] for r in conn.execute(f"SELECT DISTINCT {d} FROM plan WHERE {d} IS NOT NULL ORDER BY 1")]
            for d in PLAN_DIMS
        }
        missing = [f"{d}={v}" for d, vals in flt.items() for v in vals if v not in known[d]]
        sales_cov = conn.execute("SELECT MAX(month) FROM sales").fetchone()[0]
        last_day = conn.execute("SELECT MAX(order_date) FROM sales").fetchone()[0]
        empty = PlanFactResult(
            "no_plan",
            by,
            {"month_from": month_from, "month_to": month_to},
            0.0,
            0.0,
            None,
            [],
            [],
            [],
            plan_coverage,
            [],
            flt,
        )
        if missing:
            empty.outcome = "no_entity"
            empty.caveats = [
                f"{NOT_FOUND_PREFIX} в плане: {', '.join(missing)}. Есть: "
                + "; ".join(f"{d}: {', '.join(v)}" for d, v in known.items() if v)
                + "."
            ]
            return empty
        if not months:
            note = (
                f"Плана за {month_from or '…'}..{month_to or '…'} нет; план есть за "
                f"{plan_coverage['month_from']}..{plan_coverage['month_to']}."
            )
            alt = _nearest_year(conn, month_from, month_to, sales_cov) if month_from and month_to else None
            if alt is None:
                empty.caveats = [note]
                return empty
            conn.close()
            res = plan_fact(filters=filters, by=by, month_from=alt[0], month_to=alt[1], db=path)
            span = alt[0] if alt[0] == alt[1] else f"{alt[0]}..{alt[1]}"
            asked = month_from if month_from == month_to else f"{month_from}..{month_to}"
            res.assumption = (
                f"За {asked} плана нет (план есть за {plan_coverage['month_from']}..{plan_coverage['month_to']}); "
                f"считаю тот же период с планом: {span}."
            )
            res.caveats.insert(0, res.assumption)
            return res
        fact_months = [m for m in months if sales_cov and m <= sales_cov]
        caveats: list[str] = []
        if len(fact_months) < len(months):
            caveats.append(
                f"Факта за {', '.join(m for m in months if m not in fact_months)} ещё нет (продажи в выгрузке по "
                f"{sales_cov}) — эти месяцы плана не сравниваются."
            )
        months = fact_months
        if not months:
            empty.outcome = "no_rows"
            empty.caveats = caveats
            return empty
        pw, pp = _plan_where(flt, months)
        group = f"{by}, " if by else ""
        plan_rows = {
            (r[0] if by else None): r[-1]
            for r in conn.execute(
                f"SELECT {group}SUM(amount) FROM plan WHERE effective = 1 AND {pw}" + (f" GROUP BY {by}" if by else ""),
                pp,
            )
        }
        versions = _versions(conn, pw, pp)
        unmapped = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM plan WHERE effective = 1 AND {pw} "
            "AND (region IS NULL OR category IS NULL)",
            pp,
        ).fetchone()
        plan_sql = f"SELECT {group}SUM(amount) FROM plan WHERE effective = 1 AND {pw}" + (
            f" GROUP BY {by}" if by else ""
        )
    finally:
        conn.close()
    if unmapped[0]:
        caveats.append(
            f"В плане {unmapped[0]} строк на {unmapped[1]:,.0f} ₽ с регионом или категорией не из справочника — "
            "в разбивке их нет (находка unknown_value).".replace(",", " ")
        )

    fact_filters = dict(flt)
    to_date = min(date_to, last_day) if date_to and last_day else date_to
    fact = query(
        "revenue",
        filters=fact_filters or None,
        by=[by] if by else None,
        month_from=months[0],
        month_to=months[-1],
        limit=50,
        db=path,
        date_from=f"{months[0]}-01" if to_date else None,
        date_to=to_date,
    )
    if len(months) != _span(months[0], months[-1]):
        caveats.append(f"План есть не за все месяцы периода; сравниваются {', '.join(months)}.")
    caveats += [c for c in fact.passport.caveats if not c.startswith(NOT_FOUND_PREFIX)]
    fact_by = {(r.get(by) if by else None): float(r["revenue"]) for r in fact.rows} if by else {None: fact.total}
    keys = sorted(plan_rows, key=lambda k: str(k))
    outside = {k: v for k, v in fact_by.items() if k not in plan_rows and v}
    if outside:
        caveats.append(
            "Выручка вне групп плана (в план-факт не вошла): "
            + "; ".join(f"{k}: {v:,.0f} ₽".replace(",", " ") for k, v in outside.items())
            + "."
        )
    rows = []
    for k in keys:
        p, f = float(plan_rows.get(k) or 0.0), float(fact_by.get(k) or 0.0)
        rows.append(
            {
                **({by: k} if by else {}),
                "plan": round(p, 2),
                "fact": round(f, 2),
                "pct": _pct(f, p),
                "diff": round(f - p, 2),
                "met": (f >= p) if p else None,
            }
        )
    if to_date:
        day = dt.date.fromisoformat(to_date)
        elapsed, days = day.day, calendar.monthrange(day.year, day.month)[1]
        for r in rows:
            fc, pl = float(r["fact"] or 0.0) / elapsed * days, float(r["plan"] or 0.0)
            r.update(
                days_elapsed=elapsed,
                days_in_month=days,
                forecast=round(fc, 2),
                forecast_pct=_pct(fc, pl),
                on_track=(fc >= pl) if pl else None,
            )
        if date_to and to_date != date_to:
            caveats.insert(0, f"Данные по {day.strftime('%d.%m.%Y')}: факт к дате — за {elapsed} дн. из {days}.")
    rows.sort(key=lambda r: (r["pct"] is None, r["pct"] if r["pct"] is not None else 0))
    total_plan = round(sum(float(v or 0) for v in plan_rows.values()), 2)
    total_fact = round(fact.total, 2)
    # выполнение, если бы во всех месяцах с несколькими версиями действовала эта версия
    for v in versions:
        same = [x for x in versions if x["version"] == v["version"]]
        alt = total_plan + sum(x["month_plan_if_used"] - x["month_plan_effective"] for x in same)
        v["total_plan_if_used"] = round(alt, 2)
        v["pct_if_used"] = _pct(total_fact, alt)
    passport = {
        "metric": "plan_fact",
        "formula": FORMULA + (" " + FORECAST_FORMULA if to_date else ""),
        "filters": flt,
        "by": [by] if by else [],
        "period": {"month_from": months[0], "month_to": months[-1], **({"date_to": to_date} if to_date else {})},
        "data_coverage": fact.passport.data_coverage,
        "plan_coverage": plan_coverage,
        "total": total_fact,
        "plan": total_plan,
        "pct": _pct(total_fact, total_plan),
        "plan_sql": plan_sql,
        "plan_params": pp,
        "sql": fact.passport.sql,
        "params": fact.passport.params,
        "source": fact.passport.source,
        "caveats": caveats,
        "versions": versions,
        "outcome": "ok",
    }
    return PlanFactResult(
        "ok",
        by,
        {"month_from": months[0], "month_to": months[-1]},
        total_plan,
        total_fact,
        _pct(total_fact, total_plan),
        rows,
        versions,
        months,
        plan_coverage,
        caveats,
        flt,
        passport,
    )


def _nearest_year(
    conn: sqlite3.Connection, month_from: str, month_to: str, sales_cov: str | None
) -> tuple[str, str] | None:
    """Тот же период ±1…3 года, где есть и план, и факт; ближайший, при равенстве — позже (П-8, D-58)."""
    for k in (1, -1, 2, -2, 3, -3):
        a, b = f"{int(month_from[:4]) + k:04d}{month_from[4:]}", f"{int(month_to[:4]) + k:04d}{month_to[4:]}"
        has_plan = conn.execute("SELECT 1 FROM plan WHERE month BETWEEN ? AND ? LIMIT 1", (a, b)).fetchone()
        if has_plan and sales_cov and a <= sales_cov:
            return a, b
    return None


def _span(a: str, b: str) -> int:
    return (int(b[:4]) - int(a[:4])) * 12 + int(b[5:7]) - int(a[5:7]) + 1


def _versions(conn: sqlite3.Connection, pw: str, pp: list[Any]) -> list[dict[str, Any]]:
    """Месяцы периода с несколькими версиями плана: сумма каждой версии в срезе, действует ли она во всех своих
    ячейках, и план месяца, если бы действовала она (ячейки без этой версии — с действующей)."""
    cells = conn.execute(
        f"SELECT month, COALESCE(region, region_raw), COALESCE(category, category_raw), file, version, amount, "
        f"effective, comment FROM plan WHERE {pw} ORDER BY month",
        pp,
    ).fetchall()
    by_month: dict[str, dict[tuple[Any, ...], dict[str, tuple[float, int, str]]]] = {}
    for month, region, category, file, version, amount, eff, comment in cells:
        by_month.setdefault(month, {}).setdefault((region, category, file), {})[version] = (
            float(amount),
            int(eff),
            comment or "",
        )
    out = []
    for month, month_cells in by_month.items():
        names = sorted({v for c in month_cells.values() for v in c}, key=version_key)
        if len(names) < 2:
            continue
        effective_total = sum(a for c in month_cells.values() for a, e, _ in c.values() if e)
        for v in names:
            mine = [c[v] for c in month_cells.values() if v in c]
            alt = sum(c[v][0] if v in c else next(a for a, e, _ in c.values() if e) for c in month_cells.values())
            out.append(
                {
                    "month": month,
                    "version": v,
                    "plan": round(sum(a for a, _, _ in mine), 2),
                    "effective": all(e for _, e, _ in mine),
                    "comment": next((c for _, _, c in mine if c), ""),
                    "month_plan_if_used": round(alt, 2),
                    "month_plan_effective": round(effective_total, 2),
                }
            )
    return out
