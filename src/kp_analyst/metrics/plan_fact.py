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

from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.etl.plan import version_key
from kp_analyst.metrics.query import (
    NOT_FOUND_PREFIX,
    PRIOR_PREFIX,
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
RETURNS_FORMULA = (
    "Выполнение считается за вычетом возвратов (D-72): fact_net = отгружено (fact) − возвраты, пришедшие в этом "
    "периоде (по дате возврата, регион и категория — по строке продажи); pct_net — выполнение за вычетом возвратов, "
    "pct — по отгрузкам. returns_prior — из этих возвратов те, что относятся к отгрузкам раньше периода (prior_from.."
    "prior_to — месяцы тех отгрузок): под вопросом выполнение плана того периода. returns_of_shipments — все возвраты "
    "по отгрузкам этого периода, когда бы их ни вернули; pct_net_shipments — выполнение без них."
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
    returns: float = 0.0  # возвраты, пришедшие в периоде (D-72)
    fact_net: float | None = None
    pct_net: float | None = None

    def payload(self) -> dict[str, Any]:
        """Что уходит в LLM. Комментарий версии — свободный текст из файла заказчика: только в паспорте человеку."""
        out = asdict(self)
        out.pop("passport")
        out["versions"] = [{k: v for k, v in x.items() if k != "comment"} for x in out["versions"]]
        out["formula"] = FORMULA
        return out


def _pct(fact: float, plan: float) -> float | None:
    return round(fact / plan * 100, 1) if plan else None


def _plan_returns(
    path: Path, by: str | None, flt: dict[str, list[str]], d_from: str, d_to: str
) -> tuple[dict[Any, dict[str, Any]], dict[Any, dict[str, Any]]]:
    """Возвраты для план-факта (D-72): по дате возврата в периоде (и сколько из них — к отгрузкам раньше периода)
    и по отгрузкам периода (когда бы ни вернули). Группа — регион или категория строки продажи (D-61)."""
    orders = "(SELECT order_id, MIN(order_date) AS od FROM sales GROUP BY order_id)"
    g = f"r.{by}" if by else "NULL"
    fw, fp = [], []
    for dim, values in flt.items():
        fw.append(f"r.{dim} IN ({','.join('?' * len(values))})")
        fp.extend(values)
    extra = "".join(f" AND {w}" for w in fw)
    conn = _connect(path)
    try:
        by_return = {
            k: {
                "amount": float(a or 0),
                "prior": float(pr or 0),
                "prior_from": (pf or "")[:7] or None,
                "prior_to": (pt or "")[:7] or None,
            }
            for k, a, pr, pf, pt in conn.execute(
                f"SELECT {g}, SUM(r.amount), SUM(CASE WHEN o.od < ? THEN r.amount ELSE 0 END), "
                "MIN(CASE WHEN o.od < ? THEN o.od END), MAX(CASE WHEN o.od < ? THEN o.od END) "
                f"FROM returns r LEFT JOIN {orders} o ON o.order_id = r.order_id "
                f"WHERE r.return_date BETWEEN ? AND ?{extra} GROUP BY 1",
                [d_from, d_from, d_from, d_from, d_to, *fp],
            )
        }
        by_shipment = {
            k: {"amount": float(a or 0), "later": float(lt or 0), "later_to": (lm or "")[:7] or None}
            for k, a, lt, lm in conn.execute(
                f"SELECT {g}, SUM(r.amount), SUM(CASE WHEN r.return_date > ? THEN r.amount ELSE 0 END), "
                "MAX(CASE WHEN r.return_date > ? THEN r.return_date END) "
                f"FROM returns r JOIN {orders} o ON o.order_id = r.order_id "
                f"WHERE o.od BETWEEN ? AND ?{extra} GROUP BY 1",
                [d_to, d_to, d_from, d_to, *fp],
            )
        }
    finally:
        conn.close()
    return by_return, by_shipment


def _returns_caveats(
    rows: list[dict[str, Any]],
    by: str | None,
    path: Path,
    flt: dict[str, list[str]],
    months: list[str],
    depth: int,
) -> list[str]:
    """Возвраты к отгрузкам другого периода — оговорку пишет код, с числами того периода (D-72): модель путала,
    к какому периоду относится «выполнение без вернувшихся отгрузок»."""
    share = load_dictionaries().returns_note_share
    out = []
    for r in rows:
        name = r.get(by) if by else "Итого"
        fact = float(r["fact"] or 0)
        if not fact:
            continue
        if r["returned_later"] >= share * fact:
            out.append(
                f"{PRIOR_PREFIX}: {name} — из отгрузок {months[0]}..{months[-1]} позже вернули "
                f"{_rub(r['returned_later'])} ₽; без всех вернувшихся отгрузок выполнение плана этого периода — "
                f"{_p(r['pct_net_shipments'])} % вместо {_p(r['pct'])} % по отгрузкам: выполнение под вопросом."
            )
        if r["returns_prior"] >= share * fact and r["prior_from"] and depth == 0 and by in (None, "region"):
            span = r["prior_from"] if r["prior_from"] == r["prior_to"] else f"{r['prior_from']}..{r['prior_to']}"
            prior = plan_fact(
                filters={**flt, **({"region": [name]} if by else {})},
                by=by,
                month_from=r["prior_from"],
                month_to=r["prior_to"],
                db=path,
                _prior_depth=1,
            )
            pr = next((x for x in prior.rows if (x.get(by) if by else None) == (name if by else None)), None)
            tail = (
                f": план {span} — {_p(pr['pct'])} % по отгрузкам, без вернувшихся — "
                f"{_p(pr.get('pct_net_shipments', pr['pct']))} %"
                if pr
                else ""
            )
            out.append(
                f"{PRIOR_PREFIX}: {name} — {_rub(r['returns_prior'])} ₽ возвратов этого периода относятся к "
                f"отгрузкам {span}; под вопросом выполнение плана того периода{tail}."
            )
    return out


def plan_months(db: Path | None = None) -> set[str]:
    """Месяцы, на которые в clean.db есть план (пусто — плана нет или базы нет)."""
    path = db or clean_db_path()
    if not path.exists():
        return set()
    conn = _connect(path)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'plan'").fetchone():
            return set()
        return {r[0] for r in conn.execute("SELECT DISTINCT month FROM plan")}
    finally:
        conn.close()


FUTURE_FORMULA = (
    "Факта за месяц ещё нет (он после конца данных). Прогноз = выручка за последние 28 дней данных ÷ 28 × дней в "
    "месяце (темп отгрузок; возвраты не вычтены). Год назад — факт того же месяца прошлого года (отгрузки). "
    "Отношение плана к прошлому году — план ÷ факт года назад."
)


def _future_plan(
    conn: sqlite3.Connection,
    path: Path,
    by: str | None,
    flt: dict[str, list[str]],
    months: list[str],
    last_day: str,
    plan_coverage: dict[str, str | None],
) -> PlanFactResult:
    pw, pp = _plan_where(flt, months)
    group = f"{by}, " if by else ""
    plan_rows = {
        (r[0] if by else None): float(r[-1] or 0)
        for r in conn.execute(
            f"SELECT {group}SUM(amount) FROM plan WHERE effective = 1 AND {pw}" + (f" GROUP BY {by}" if by else ""), pp
        )
    }
    end = dt.date.fromisoformat(last_day)
    start = end - dt.timedelta(days=27)
    pace = query(
        "revenue",
        filters=flt or None,
        by=[by] if by else None,
        date_from=start.isoformat(),
        date_to=last_day,
        db=path,
        limit=50,
    )
    ya_from = f"{int(months[0][:4]) - 1}{months[0][4:]}"
    ya_to = f"{int(months[-1][:4]) - 1}{months[-1][4:]}"
    ya = query(
        "revenue", filters=flt or None, by=[by] if by else None, month_from=ya_from, month_to=ya_to, db=path, limit=50
    )
    days = sum(calendar.monthrange(int(m[:4]), int(m[5:7]))[1] for m in months)
    pace_by = {(r.get(by) if by else None): float(r["revenue"]) for r in pace.rows} if by else {None: pace.total}
    ya_by = {(r.get(by) if by else None): float(r["revenue"]) for r in ya.rows} if by else {None: ya.total}
    rows = []
    for k in sorted(plan_rows, key=lambda x: str(x)):
        pl = plan_rows[k]
        fc = pace_by.get(k, 0.0) / 28 * days
        yv = ya_by.get(k, 0.0)
        rows.append(
            {
                **({by: k} if by else {}),
                "plan": round(pl, 2),
                "pace_28d": round(pace_by.get(k, 0.0), 2),
                "forecast": round(fc, 2),
                "forecast_pct": _pct(fc, pl),
                "on_track": (fc >= pl) if pl else None,
                "ya_fact": round(yv, 2),
                "plan_vs_ya_pct": round((pl / yv - 1) * 100, 1) if yv else None,
            }
        )
    rows.sort(key=lambda r: (r["forecast_pct"] is None, r["forecast_pct"] or 0))
    total_plan = round(sum(plan_rows.values()), 2)
    total_fc = round(sum(float(r["forecast"] or 0) for r in rows), 2)
    total_ya = round(sum(float(r["ya_fact"] or 0) for r in rows), 2)
    span = months[0] if len(months) == 1 else f"{months[0]}..{months[-1]}"
    ya_span = ya_from if ya_from == ya_to else f"{ya_from}..{ya_to}"
    assumption = (
        f"{span}: факта ещё нет (данные по {end:%d.%m.%Y}); план {_rub(total_plan)} ₽; при темпе последних 28 дней — "
        f"{_rub(total_fc)} ₽ ({_p(_pct(total_fc, total_plan))} % плана); {ya_span} был {_rub(total_ya)} ₽"
        + (f" — план выше на {_p((total_plan / total_ya - 1) * 100)} %." if total_ya and total_plan > total_ya else ".")
    )
    period: dict[str, str | None] = {"month_from": months[0], "month_to": months[-1]}
    passport = {
        "metric": "plan_fact",
        "formula": FUTURE_FORMULA,
        "filters": flt,
        "by": [by] if by else [],
        "period": period,
        "plan_coverage": plan_coverage,
        "total": total_fc,
        "plan": total_plan,
        "pct": _pct(total_fc, total_plan),
        "sql": pace.passport.sql,
        "params": pace.passport.params,
        "source": pace.passport.source,
        "caveats": [assumption],
        "versions": [],
        "outcome": "forecast",
    }
    res = PlanFactResult(
        "forecast", by, period, total_plan, 0.0, None, rows, [], months, plan_coverage, [assumption], flt, passport
    )
    res.assumption = assumption
    return res


def _p(v: float | None) -> str:
    return "—" if v is None else f"{v:.1f}".replace(".", ",")


def _rub(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ")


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
    _prior_depth: int = 0,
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
        future = [m for m in months if m not in fact_months]
        months = fact_months
        if not months:
            if future and last_day:
                # месяц после конца данных, на который есть план (задание 11, п.2): план, прогноз по темпу, год назад
                return _future_plan(conn, path, by, flt, future, last_day, plan_coverage)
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
    # своя оговорка о возвратах к другому периоду — подробнее (с числами плана того периода), общую не дублируем
    caveats += [c for c in fact.passport.caveats if not c.startswith((NOT_FOUND_PREFIX, PRIOR_PREFIX))]
    fact_by = {(r.get(by) if by else None): float(r["revenue"]) for r in fact.rows} if by else {None: fact.total}
    keys = sorted(plan_rows, key=lambda k: str(k))
    outside = {k: v for k, v in fact_by.items() if k not in plan_rows and v}
    if outside:
        caveats.append(
            "Выручка вне групп плана (в план-факт не вошла): "
            + "; ".join(f"{k}: {v:,.0f} ₽".replace(",", " ") for k, v in outside.items())
            + "."
        )
    d_from = f"{months[0]}-01"
    last_m = dt.date.fromisoformat(f"{months[-1]}-01")
    d_to = to_date or f"{months[-1]}-{calendar.monthrange(last_m.year, last_m.month)[1]:02d}"
    ret_by, ship_by = _plan_returns(path, by, flt, d_from, d_to)
    rows = []
    for k in keys:
        p, f = float(plan_rows.get(k) or 0.0), float(fact_by.get(k) or 0.0)
        rr = ret_by.get(k, {"amount": 0.0, "prior": 0.0, "prior_from": None, "prior_to": None})
        sh = ship_by.get(k, {"amount": 0.0, "later": 0.0, "later_to": None})
        net = f - rr["amount"]
        rows.append(
            {
                **({by: k} if by else {}),
                "plan": round(p, 2),
                "fact": round(f, 2),
                "pct": _pct(f, p),
                "returns": round(rr["amount"], 2),
                "returns_pct_of_fact": round(rr["amount"] / f * 100, 1) if f else None,
                "fact_net": round(net, 2),
                "pct_net": _pct(net, p),
                "diff": round(net - p, 2),
                "met": (net >= p) if p else None,  # выполнение — за вычетом возвратов (D-72)
                "met_shipped": (f >= p) if p else None,
                "returns_prior": round(rr["prior"], 2),
                "prior_from": rr["prior_from"],
                "prior_to": rr["prior_to"],
                "returns_of_shipments": round(sh["amount"], 2),
                "returned_later": round(sh["later"], 2),
                "pct_net_shipments": _pct(f - sh["amount"], p),
            }
        )
    caveats += _returns_caveats(rows, by, path, flt, months, _prior_depth)
    share = load_dictionaries().returns_note_share
    for r in rows:
        # «без вернувшихся отгрузок» — только где их заметно: иначе модель путала это число с «по отгрузкам»
        if float(r["returned_later"]) < share * float(r["fact"] or 0) or not r["fact"]:
            for k in ("returns_of_shipments", "returned_later", "pct_net_shipments"):
                r.pop(k, None)
        # то же для возвратов к отгрузкам раньше периода: мелкие модель называла «возвратами прошлого месяца»
        if float(r["returns_prior"]) < share * float(r["fact"] or 0) or not r["fact"]:
            for k in ("returns_prior", "prior_from", "prior_to"):
                r.pop(k, None)
    if to_date:
        day = dt.date.fromisoformat(to_date)
        elapsed, days = day.day, calendar.monthrange(day.year, day.month)[1]
        for r in rows:
            # прогноз — темп отгрузок; пришедшие возвраты вычитаются, будущие не угадываются
            fc, pl = float(r["fact"] or 0.0) / elapsed * days - float(r["returns"]), float(r["plan"] or 0.0)
            r.update(
                days_elapsed=elapsed,
                days_in_month=days,
                forecast=round(fc, 2),
                forecast_pct=_pct(fc, pl),
                on_track=(fc >= pl) if pl else None,
            )
        if date_to and to_date != date_to:
            caveats.insert(0, f"Данные по {day.strftime('%d.%m.%Y')}: факт к дате — за {elapsed} дн. из {days}.")
    rows.sort(key=lambda r: (r["pct_net"] is None, r["pct_net"] if r["pct_net"] is not None else 0))
    total_plan = round(sum(float(v or 0) for v in plan_rows.values()), 2)
    total_fact = round(fact.total, 2)
    total_ret = round(sum(x["amount"] for x in ret_by.values()), 2)
    total_net = round(total_fact - total_ret, 2)
    # выполнение, если бы во всех месяцах с несколькими версиями действовала эта версия
    for v in versions:
        same = [x for x in versions if x["version"] == v["version"]]
        alt = total_plan + sum(x["month_plan_if_used"] - x["month_plan_effective"] for x in same)
        v["total_plan_if_used"] = round(alt, 2)
        v["pct_if_used"] = _pct(total_fact, alt)
    passport = {
        "metric": "plan_fact",
        "formula": FORMULA + " " + RETURNS_FORMULA + (" " + FORECAST_FORMULA if to_date else ""),
        "filters": flt,
        "by": [by] if by else [],
        "period": {"month_from": months[0], "month_to": months[-1], **({"date_to": to_date} if to_date else {})},
        "data_coverage": fact.passport.data_coverage,
        "plan_coverage": plan_coverage,
        "total": total_fact,
        "plan": total_plan,
        "pct": _pct(total_fact, total_plan),
        "returns": total_ret,
        "fact_net": total_net,
        "pct_net": _pct(total_net, total_plan),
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
        None,
        total_ret,
        total_net,
        _pct(total_net, total_plan),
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
