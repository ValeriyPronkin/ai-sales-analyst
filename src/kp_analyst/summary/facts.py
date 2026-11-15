"""Факты сводки недели (I-16): все числа считает код — те же функции, что у ответов чата (D-29).

Неделя — пн–вс по дате заказа. Если данные кончаются раньше воскресенья — неделя неполная: сравнения (к прошлой
неделе, к той же неделе год назад) — по равному числу дней. Месяц к дате — с 1-го числа по последний день недели
в данных. Пороги — `config/summary.toml`. Ни городов, ни дат, ни кодов в коде нет (D-11).
"""

from __future__ import annotations

import calendar
import datetime as dt
import math
import os
import sqlite3
import statistics
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.config import REPO_ROOT
from kp_analyst.detectors.gaps import find_gaps
from kp_analyst.etl.build import UNKNOWN_REGION
from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.metrics.plan_fact import plan_fact
from kp_analyst.metrics.query import MANAGER_PREFIX, QueryError, _connect, clean_db_path, query
from kp_analyst.metrics.returns import returns_breakdown

DEFAULT_CONFIG = REPO_ROOT / "config" / "summary.toml"
CLIENT_PREFIX = "client#"
MAD_K = 0.6745
# находки ETL: исправлено автоматически / сообщить ИТ (остальные классы — справочно, в сводку не идут)
AUTO_FIXED = {
    "scale_fixed": "цена в 100 раз — исправлено",
    "unit_converted": "граммы вместо кг — пересчитано",
    "discount_fraction": "скидка долей вместо % — пересчитано",
    "duplicate_exact": "дубли строк — исключены",
    "date_format": "даты не в ISO — приведены",
}
TO_IT = {
    "unknown_code": "код менеджера не из справочника",
    "client_not_in_crm": "продажи клиентам, которых нет в CRM",
    "empty_code": "пустой код менеджера",
}


def load_summary_config(path: Path | None = None) -> dict[str, Any]:
    path = path or Path(os.environ.get("KP_SUMMARY_CONFIG", str(DEFAULT_CONFIG)))
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _d(x: dt.date) -> str:
    return x.isoformat()


def _year_ago(x: dt.date) -> dt.date:
    return dt.date(x.year - 1, x.month, min(x.day, calendar.monthrange(x.year - 1, x.month)[1]))


@dataclass
class Period:
    week_from: str
    week_to: str  # воскресенье
    end: str  # последний день недели в данных
    days: int
    incomplete: bool
    prev_from: str
    prev_to: str
    ya_from: str
    ya_to: str
    month_from: str  # 1-е число месяца к дате
    last_day: str  # последний день данных


def week_period(week: str | None, db: Path | None = None) -> Period:
    """week — любой день нужной недели (ГГГГ-ММ-ДД); None — последняя неделя данных."""
    conn = _connect(db or clean_db_path())
    try:
        last = conn.execute("SELECT MAX(order_date) FROM sales WHERE in_revenue = 1").fetchone()[0]
    finally:
        conn.close()
    if not last:
        raise QueryError("в данных нет продаж")
    last_day = dt.date.fromisoformat(last)
    try:
        day = dt.date.fromisoformat(week) if week else last_day
    except ValueError as exc:
        raise QueryError(f"неделя — любой её день, ГГГГ-ММ-ДД, а не {week!r}") from exc
    mon = day - dt.timedelta(days=day.weekday())
    sun = mon + dt.timedelta(days=6)
    if mon > last_day:
        raise QueryError(f"данные заканчиваются {last_day:%d.%m.%Y} — неделя с {mon:%d.%m.%Y} ещё не в данных")
    end = min(sun, last_day)
    days = (end - mon).days + 1
    prev = mon - dt.timedelta(days=7)
    ya = mon - dt.timedelta(days=364)  # та же неделя (те же дни недели) год назад
    return Period(
        _d(mon),
        _d(sun),
        _d(end),
        days,
        end < sun,
        _d(prev),
        _d(prev + dt.timedelta(days=days - 1)),
        _d(ya),
        _d(ya + dt.timedelta(days=days - 1)),
        _d(end.replace(day=1)),
        last,
    )


def _pct(new: float, old: float) -> float | None:
    return round((new / old - 1) * 100, 1) if old else None


# --- 2. строка о данных ---------------------------------------------------------------------------------------


def data_warning(conn: sqlite3.Connection, p: Period) -> list[dict[str, Any]]:
    """Сбой выгрузки, который занижает цифры периода: пропуск склада внутри месяца к дате или склад отстаёт к концу."""
    start = min(p.month_from, p.week_from)
    hist_from = _d(dt.date.fromisoformat(start) - dt.timedelta(days=56))
    rows = conn.execute(
        "SELECT DISTINCT warehouse, order_date FROM sales WHERE order_date BETWEEN ? AND ? AND warehouse IS NOT NULL",
        (hist_from, p.end),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for g in find_gaps({"warehouse": w, "order_date": d} for w, d in rows):
        if g.date_to >= start and g.date_from <= p.end:
            out.append({"kind": "gap", "warehouse": g.warehouse, "date_from": g.date_from, "date_to": g.date_to})
    # незакрытый конец выгрузки (задание 13): «открытый» статус копится в последние дни
    try:
        op = conn.execute("SELECT value, note, amount FROM dq_findings WHERE class = 'open_period' LIMIT 1").fetchone()
    except sqlite3.OperationalError:  # база без находок сборки (синтетика)
        op = None
    if op:
        span, share_tail, share_usual = [*op[1].split("|"), "", ""][:3]
        o_from, o_to = span.split("..")
        if o_to >= start and o_from <= p.end:
            out.append(
                {
                    "kind": "open",
                    "warehouse": None,
                    "status": op[0],
                    "date_from": o_from,
                    "date_to": o_to,
                    "share_tail_pct": round(float(share_tail) * 100, 1),
                    "share_usual_pct": round(float(share_usual) * 100, 1),
                    "amount": round(float(op[2] or 0), 2),
                }
            )
    # склад отстаёт: его последний день раньше последнего рабочего дня остальных складов
    last_by = dict(
        conn.execute(
            "SELECT warehouse, MAX(order_date) FROM sales WHERE order_date BETWEEN ? AND ? AND warehouse IS NOT NULL "
            "GROUP BY warehouse",
            (hist_from, p.end),
        ).fetchall()
    )
    if len(last_by) > 1:
        common = max(last_by.values())
        for w, last in sorted(last_by.items()):
            # не меньше двух рабочих дней (как у детектора пропусков): один день — обычный разброс
            lag = conn.execute(
                "SELECT COUNT(DISTINCT order_date) FROM sales WHERE order_date > ? AND order_date <= ?",
                (last, common),
            ).fetchone()[0]
            covered = any(x["warehouse"] == w and x["date_to"] >= common for x in out)  # пропуск уже назван
            if lag >= 2 and last >= start and not covered:
                nxt = _d(dt.date.fromisoformat(last) + dt.timedelta(days=1))
                out.append({"kind": "lag", "warehouse": w, "date_from": nxt, "date_to": common})
    return out


def _regions_of_warehouses(conn: sqlite3.Connection, warehouses: set[str], p: Period) -> set[str]:
    """Регионы, у которых через эти склады шло ≥ 20 % выручки за 8 недель до периода — их цифры задеты сбоем."""
    if not warehouses:
        return set()
    hist_to = _d(dt.date.fromisoformat(p.week_from) - dt.timedelta(days=1))
    hist_from = _d(dt.date.fromisoformat(p.week_from) - dt.timedelta(days=56))
    out = set()
    for region, share in conn.execute(
        f"SELECT region, SUM(CASE WHEN warehouse IN ({','.join('?' * len(warehouses))}) THEN amount ELSE 0 END) "
        "/ SUM(amount) FROM sales WHERE in_revenue = 1 AND order_date BETWEEN ? AND ? AND region IS NOT NULL "
        "GROUP BY region",
        [*sorted(warehouses), hist_from, hist_to],
    ):
        if share and share >= 0.2:
            out.add(region)
    return out


def reason_info(conn: sqlite3.Connection, code: str | None, p: Period) -> dict[str, Any]:
    """Код причины возврата: расшифровка — если почти у всех его возвратов один комментарий в выгрузке; новый — если
    впервые встретился в этом или прошлом месяце (сам по себе сигнал, задание 10)."""
    if not code:
        return {}
    n, first = conn.execute(
        "SELECT COUNT(*), MIN(return_date) FROM returns WHERE reason_code = ? AND return_date <= ?", (code, p.end)
    ).fetchone()
    top = conn.execute(
        "SELECT TRIM(comment), COUNT(*) FROM returns WHERE reason_code = ? AND return_date <= ? "
        "AND TRIM(COALESCE(comment, '')) <> '' GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
        (code, p.end),
    ).fetchone()
    label = top[0] if top and n >= 5 and top[1] >= 0.9 * n and len(top[0]) <= 60 else None
    prev_month = _d(_add_months(dt.date.fromisoformat(p.month_from), -1))
    return {"code": code, "label": label, "first_date": first, "new": bool(first and first >= prev_month), "count": n}


def prior_returns_detail(conn: sqlite3.Connection, region: str, p: Period) -> dict[str, Any]:
    """Возвраты месяца к дате по филиалу, относящиеся к отгрузкам раньше месяца: код причины, клиенты, даты отгрузок."""
    orders = "(SELECT order_id, MIN(order_date) AS od FROM sales GROUP BY order_id)"
    base = (
        f"FROM returns r JOIN {orders} o ON o.order_id = r.order_id WHERE r.region = ? "
        "AND r.return_date BETWEEN ? AND ? AND o.od < ?"
    )
    args = (region, p.month_from, p.end, p.month_from)
    reason = conn.execute(
        f"SELECT r.reason_code, SUM(r.amount) {base} GROUP BY 1 ORDER BY 2 DESC LIMIT 1", args
    ).fetchone()
    first, last = conn.execute(
        f"SELECT MIN(o.od), MAX(o.od) {base} AND r.reason_code IS ?", (*args, reason[0] if reason else None)
    ).fetchone()
    clients = [
        {"client_id": cid, "amount": round(float(a), 2)}
        for cid, a in conn.execute(
            f"SELECT r.client_id, SUM(r.amount) {base} AND r.client_id IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 3",
            args,
        )
    ]
    info = _client_info(conn, [c["client_id"] for c in clients])
    for c in clients:
        c.update(info.get(c["client_id"], {"client": f"{CLIENT_PREFIX}{c['client_id']}"}))
    return {
        "reason": reason_info(conn, reason[0], p) if reason else {},
        "reason_amount": round(float(reason[1]), 2) if reason else 0.0,
        "ship_from": first,
        "ship_to": last,
        "clients": clients,
    }


# --- 3. план к дате -------------------------------------------------------------------------------------------


def explain_region(conn: sqlite3.Connection, region: str, p: Period) -> dict[str, Any]:
    """Месяц к дате против того же периода год назад по клиентам региона: кто не покупал, кто сократил, кто новый."""
    end = dt.date.fromisoformat(p.end)
    ya_end = _year_ago(end)
    cur, ya = (p.month_from, p.end), (_d(ya_end.replace(day=1)), _d(ya_end))
    gone = down = new = 0.0
    n_gone = 0
    for _cid, a, b in conn.execute(
        "SELECT client_id, SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END), "
        "SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END) FROM sales WHERE in_revenue = 1 "
        "AND region = ? AND (order_date BETWEEN ? AND ? OR order_date BETWEEN ? AND ?) GROUP BY client_id",
        (*ya, *cur, region, *ya, *cur),
    ):
        a, b = float(a), float(b)
        if a > 0 and b == 0:
            gone -= a
            n_gone += 1
        elif a > 0:
            down += b - a
        else:
            new += b
    return {
        "diff": round(gone + down + new, 2),
        "gone": round(gone, 2),
        "gone_clients": n_gone,
        "others": round(down, 2),
        "new": round(new, 2),
    }


def plan_to_date(p: Period, cfg: dict[str, Any], db: Path | None) -> dict[str, Any]:
    pf = plan_fact(date_to=p.end, db=db)
    end = dt.date.fromisoformat(p.end)
    ya_end = _year_ago(end)
    ya = query(by=["region"], date_from=_d(ya_end.replace(day=1)), date_to=_d(ya_end), db=db, limit=50)
    ya_by = {r["region"]: float(r["revenue"]) for r in ya.rows}
    closed = end.day == calendar.monthrange(end.year, end.month)[1]
    share = load_dictionaries().returns_note_share
    rows = []
    for r in pf.rows:
        region = r.get("region")
        fc_raw = r.get("forecast")
        fc = float(fc_raw if fc_raw is not None else (r["fact_net"] or 0.0))
        fact = float(r["fact"])
        row = {
            "region": region,
            "fact": r["fact"],  # отгружено
            "returns": r["returns"],
            "fact_net": r["fact_net"],
            "plan": r["plan"],
            "pct": r["pct"],  # по отгрузкам
            "pct_net": r["pct_net"],  # выполнение — за вычетом возвратов (D-72)
            "met": r["met"],
            "met_shipped": r["met_shipped"],
            "returns_big": bool(fact and r["returns"] / fact >= share),
            "returns_pct_of_fact": r["returns_pct_of_fact"],
            "forecast": round(fc, 2),
            "forecast_pct": r.get("forecast_pct"),
            "on_track": r.get("on_track"),
            "ya_fact": round(ya_by.get(region, 0.0), 2),
            "ya_pct": _pct(fact, ya_by.get(region, 0.0)),
            "suspicious": bool(r.get("forecast_pct") and r["forecast_pct"] >= cfg["plan"]["suspicious_forecast_pct"]),
            "returns_prior": r.get("returns_prior", 0.0),
            "prior_from": r.get("prior_from"),
            "prior_to": r.get("prior_to"),
        }
        if fact and row["returns_prior"] / fact >= share and row["prior_from"]:
            # возвраты к отгрузкам прошлого периода: под вопросом выполнение плана ТОГО периода (задание 10, п.1)
            prior = plan_fact(month_from=r["prior_from"], month_to=r["prior_to"], db=db, filters={"region": region})
            pr = next((x for x in prior.rows if x.get("region") == region), None)
            if pr:
                row["prior_check"] = {
                    "month_from": r["prior_from"],
                    "month_to": r["prior_to"],
                    "plan": pr["plan"],
                    "fact": pr["fact"],
                    "pct": pr["pct"],
                    "returns_of_shipments": pr.get("returns_of_shipments", 0.0),
                    "pct_net_shipments": pr.get("pct_net_shipments", pr["pct"]),
                    "passport": prior.passport,
                }
        rows.append(row)
    order = {r["region"]: i for i, r in enumerate(sorted(rows, key=lambda x: -float(x["plan"] or 0)))}
    rows.sort(key=lambda x: order[x["region"]])
    return {
        "outcome": pf.outcome,
        "month": p.end[:7],
        "date_to": pf.passport.get("period", {}).get("date_to", p.end),
        "closed": closed,
        "plan": pf.plan,
        "fact": pf.fact,
        "pct": pf.pct,
        "returns": pf.returns,
        "fact_net": pf.fact_net,
        "pct_net": pf.pct_net,
        "rows": rows,
        "versions": [v for v in pf.versions if v.get("effective")],
        "passports": {"plan": pf.passport, "plan_ya": {**_passport(ya), "total": ya.total}},
        "questions": {
            "plan": f"Выполнение плана {p.end[:7]} по филиалам к {end:%d.%m.%Y} и прогноз",
            "plan_ya": f"Выручка по филиалам с {ya_end.replace(day=1):%d.%m.%Y} по {ya_end:%d.%m.%Y}",
        },
    }


def _passport(r: Any) -> dict[str, Any]:
    return asdict(r.passport) if hasattr(r.passport, "__dataclass_fields__") else dict(r.passport)


# --- 5. изменения недели --------------------------------------------------------------------------------------


def week_changes(conn: sqlite3.Connection, p: Period, cfg: dict[str, Any], db: Path | None) -> dict[str, Any]:
    c = cfg["change"]
    out_rows: list[dict[str, Any]] = []
    passports: dict[str, Any] = {}
    hist_from = _d(dt.date.fromisoformat(p.week_from) - dt.timedelta(days=56))
    hist_to = _d(dt.date.fromisoformat(p.week_from) - dt.timedelta(days=1))
    avg_week = {
        r: float(a) / 8
        for r, a in conn.execute(
            "SELECT region, SUM(amount) FROM sales WHERE in_revenue = 1 AND order_date BETWEEN ? AND ? GROUP BY region",
            (hist_from, hist_to),
        )
        if r
    }
    total: dict[str, float] = {}
    for dim in ("region", "category", "channel"):
        runs = {
            k: query(by=[dim], date_from=f, date_to=t, db=db, limit=50)
            for k, (f, t) in {
                "cur": (p.week_from, p.end),
                "prev": (p.prev_from, p.prev_to),
                "ya": (p.ya_from, p.ya_to),
            }.items()
        }
        for k, r in runs.items():
            passports[f"week_{dim}_{k}"] = {**_passport(r), "total": r.total}
            total[k] = r.total
        vals = {k: {row[dim]: float(row["revenue"]) for row in r.rows} for k, r in runs.items()}
        for g in sorted(set(vals["cur"]) | set(vals["prev"])):
            if g in (None, UNKNOWN_REGION, "прочие"):
                continue
            cur, prev, ya = vals["cur"].get(g, 0.0), vals["prev"].get(g, 0.0), vals["ya"].get(g, 0.0)
            notable = []
            for base_key, base in (("prev", prev), ("ya", ya)):
                diff, pct = cur - base, _pct(cur, base)
                big = abs(diff) > c["min_rub"] or (
                    dim == "region" and abs(diff) > c["min_share_of_branch_week"] * avg_week.get(g, math.inf)
                )
                if pct is not None and abs(pct) > c["min_pct"] and big:
                    notable.append(base_key)
            if notable:
                out_rows.append(
                    {
                        "dim": dim,
                        "group": g,
                        "cur": round(cur, 2),
                        "prev": round(prev, 2),
                        "ya": round(ya, 2),
                        "prev_diff": round(cur - prev, 2),
                        "prev_pct": _pct(cur, prev),
                        "ya_diff": round(cur - ya, 2),
                        "ya_pct": _pct(cur, ya),
                        "notable": notable,
                    }
                )
    out_rows.sort(key=lambda r: (-max(abs(r["prev_diff"]), abs(r["ya_diff"])), r["dim"], str(r["group"])))
    for row in out_rows[: int(c["max_lines"])]:
        if row["dim"] == "region" and min(row["prev_diff"], row["ya_diff"]) < 0:
            row["check"] = region_drop_check(conn, str(row["group"]), p)
    return {
        "total": {
            "cur": round(total["cur"], 2),
            "prev": round(total["prev"], 2),
            "ya": round(total["ya"], 2),
            "prev_pct": _pct(total["cur"], total["prev"]),
            "ya_pct": _pct(total["cur"], total["ya"]),
        },
        "rows": out_rows[: int(c["max_lines"])],
        "more": max(0, len(out_rows) - int(c["max_lines"])),
        "passports": passports,
        "questions": {
            "week": f"Выручка по филиалам с {p.week_from} по {p.end}",
            "prev": f"Выручка по филиалам с {p.prev_from} по {p.prev_to}",
            "ya": f"Выручка по филиалам с {p.ya_from} по {p.ya_to}",
        },
    }


def region_drop_check(conn: sqlite3.Connection, region: str, p: Period) -> dict[str, Any]:
    """Резкое падение филиала — сначала выгрузка (задание 10, п.4): все ли дни загружены, не упали ли так же строки
    других филиалов на тех же складах; затем — у кого из менеджеров упало (по равным дням)."""
    cur, prev = (p.week_from, p.end), (p.prev_from, p.prev_to)
    hist_from = _d(dt.date.fromisoformat(p.week_from) - dt.timedelta(days=56))
    whs = [
        w
        for w, share in conn.execute(
            "SELECT warehouse, SUM(amount) / (SELECT SUM(amount) FROM sales WHERE in_revenue = 1 AND region = ? "
            "AND order_date BETWEEN ? AND ?) FROM sales WHERE in_revenue = 1 AND region = ? AND order_date BETWEEN ? "
            "AND ? GROUP BY warehouse",
            (region, hist_from, p.prev_to, region, hist_from, p.prev_to),
        )
        if w and share and share >= 0.2
    ]
    days = {}
    for k, (f, t) in {"cur": cur, "prev": prev}.items():
        days[k] = conn.execute(
            "SELECT COUNT(DISTINCT order_date) FROM sales WHERE region = ? AND order_date BETWEEN ? AND ?",
            (region, f, t),
        ).fetchone()[0]
    others = []
    for w in whs:
        a, b = conn.execute(
            "SELECT SUM(order_date BETWEEN ? AND ?), SUM(order_date BETWEEN ? AND ?) FROM sales WHERE warehouse = ? "
            "AND (region IS NULL OR region <> ?)",
            (*cur, *prev, w, region),
        ).fetchone()
        if b:
            others.append({"warehouse": w, "lines": int(a or 0), "lines_prev": int(b), "pct": _pct(a or 0, b)})
    wh_days = {
        w: conn.execute(
            "SELECT COUNT(DISTINCT order_date) FROM sales WHERE warehouse = ? AND order_date BETWEEN ? AND ?", (w, *cur)
        ).fetchone()[0]
        for w in whs
    }
    company_days = conn.execute(
        "SELECT COUNT(DISTINCT order_date) FROM sales WHERE order_date BETWEEN ? AND ?", cur
    ).fetchone()[0]
    load_ok = (
        days["cur"] >= days["prev"]
        and all(d >= company_days for d in wh_days.values())
        and all((o["pct"] or 0) > -30 for o in others)
    )
    mgr: list[dict[str, Any]] = sorted(
        (
            {"manager": f"{MANAGER_PREFIX}{code}" if code else None, "diff": round(float(a) - float(b), 2)}
            for code, a, b in conn.execute(
                "SELECT manager_code, SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END), "
                "SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END) FROM sales WHERE in_revenue = 1 "
                "AND region = ? AND order_date BETWEEN ? AND ? GROUP BY manager_code",
                (*cur, *prev, region, p.prev_from, p.end),
            )
        ),
        key=lambda m: (m["diff"], str(m["manager"])),
    )[:2]
    return {
        "load_ok": load_ok,
        "warehouses": whs,
        "warehouse_days": wh_days,
        "days": company_days,
        "region_days": days,
        "others_on_warehouses": others,
        "by_manager": [m for m in mgr if m["diff"] < 0],
    }


# --- 6. клиенты -----------------------------------------------------------------------------------------------


def _add_months(x: dt.date, n: int) -> dt.date:
    m = x.month - 1 + n
    y, m = x.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(x.day, calendar.monthrange(y, m)[1]))


def _client_info(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT c.client_id, c.region, c.manager_code, m.fire_date FROM clients c "
        f"LEFT JOIN managers m ON m.manager_code = c.manager_code WHERE c.client_id IN ({','.join('?' * len(ids))})",
        ids,
    ).fetchall()
    return {
        cid: {
            "client": f"{CLIENT_PREFIX}{cid}",
            "region": region,
            "manager": f"{MANAGER_PREFIX}{mc}" if mc else None,
            "manager_fired": fire,
        }
        for cid, region, mc, fire in rows
    }


def clients_facts(conn: sqlite3.Connection, p: Period, cfg: dict[str, Any]) -> dict[str, Any]:
    c = cfg["clients"]
    window = load_dictionaries().churn_window_months
    end = dt.date.fromisoformat(p.end)
    mon = dt.date.fromisoformat(p.week_from)
    # перестали покупать на этой неделе: окно без покупок (D-56) закончилось в эти дни — новое, а не повтор
    last = conn.execute(
        "SELECT client_id, MAX(order_date) FROM sales WHERE in_revenue = 1 AND order_date <= ? GROUP BY client_id",
        (p.end,),
    ).fetchall()
    lost = []
    for cid, last_date in last:
        ld = dt.date.fromisoformat(last_date)
        cross = _add_months(ld, window)
        if not (mon <= cross <= end):
            continue
        rev = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM sales WHERE in_revenue = 1 AND client_id = ? AND order_date > ? "
            "AND order_date <= ?",
            (cid, _d(_add_months(ld, -3)), last_date),
        ).fetchone()[0]
        if rev / 3 >= c["big_month_rub"]:
            lost.append({"client_id": cid, "last_date": last_date, "month_rub": round(rev / 3, 2)})
    lost.sort(key=lambda x: -x["month_rub"])
    # новые крупные: первая покупка за последние 4 недели, выручка с неё — не меньше «крупной» за месяц
    since = _d(end - dt.timedelta(days=27))
    new = [
        {"client_id": cid, "first_date": f, "rub": round(float(a), 2)}
        for cid, f, a in conn.execute(
            "SELECT client_id, MIN(order_date) AS f, SUM(amount) FROM sales WHERE in_revenue = 1 AND order_date <= ? "
            "GROUP BY client_id HAVING f >= ? ORDER BY 3 DESC",
            (p.end, since),
        )
        if a >= c["big_month_rub"]
    ]
    # резко упали: последние 28 дней к предыдущим 28 (ещё покупают — иначе это «перестали»)
    w1 = (_d(end - dt.timedelta(days=27)), p.end)
    w0 = (_d(end - dt.timedelta(days=55)), _d(end - dt.timedelta(days=28)))
    dropped = []
    for cid, r0, r1 in conn.execute(
        "SELECT client_id, SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END), "
        "SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END) FROM sales "
        "WHERE in_revenue = 1 AND order_date BETWEEN ? AND ? GROUP BY client_id",
        (*w0, *w1, w0[0], w1[1]),
    ):
        if r1 > 0 and r0 - r1 >= c["drop_rub"] and r1 <= r0 * (1 - c["drop_pct"] / 100):
            dropped.append({"client_id": cid, "before": round(r0, 2), "after": round(r1, 2), "pct": _pct(r1, r0)})
    dropped.sort(key=lambda x: -(x["before"] - x["after"]))
    for x in dropped[: int(c["max_lines"]) * 3]:
        # проверка гипотезы «разовый крупный заказ, потом возврат»: возвраты клиента за оба окна
        amt, reason = conn.execute(
            "SELECT COALESCE(SUM(amount), 0), (SELECT reason_code FROM returns WHERE client_id = ? AND return_date "
            "BETWEEN ? AND ? GROUP BY reason_code ORDER BY SUM(amount) DESC LIMIT 1) FROM returns "
            "WHERE client_id = ? AND return_date BETWEEN ? AND ?",
            (x["client_id"], w0[0], w1[1], x["client_id"], w0[0], w1[1]),
        ).fetchone()
        x["returned"], x["returned_reason"] = round(float(amt), 2), reason
    # клиенты, записанные в CRM за уволенными менеджерами и покупавшие за 3 месяца
    fired = [
        {
            "manager": f"{MANAGER_PREFIX}{code}",
            "fire_date": fire,
            "region": region,
            "clients": int(n),
            "month_rub": round(float(a) / 3, 2),
        }
        for code, fire, region, n, a in conn.execute(
            "SELECT m.manager_code, m.fire_date, m.region, COUNT(DISTINCT c.client_id), "
            "COALESCE(SUM(s.amount), 0) FROM managers m JOIN clients c ON c.manager_code = m.manager_code "
            "JOIN sales s ON s.client_id = c.client_id AND s.in_revenue = 1 AND s.order_date > ? "
            "AND s.order_date <= ? WHERE m.fire_date IS NOT NULL AND m.fire_date <> '' AND m.fire_date <= ? "
            "GROUP BY m.manager_code ORDER BY 5 DESC",
            (_d(_add_months(end, -3)), p.end, p.end),
        )
    ]
    n = int(c["max_lines"])
    info = _client_info(conn, [x["client_id"] for x in lost[:n] + new[:n] + dropped[: n * 3]])
    for x in lost[:n] + new[:n] + dropped[: n * 3]:
        x.update(info.get(x["client_id"], {"client": f"{CLIENT_PREFIX}{x['client_id']}"}))
    return {
        "window_months": window,
        "lost": lost[:n],
        "lost_more": max(0, len(lost) - n),
        "new": new[:n],
        "new_more": max(0, len(new) - n),
        "dropped": dropped[:n],
        "dropped_all": dropped[: n * 3],  # для группировки по менеджеру в главных пунктах
        "dropped_more": max(0, len(dropped) - n),
        "fired": fired,
        "windows": {"last28": list(w1), "prev28": list(w0)},
        "formula": (
            f"«Перестал покупать» — {window} мес. без покупок истекли на этой неделе; «крупный» — в среднем от "
            f"{c['big_month_rub']:,.0f} ₽ в месяц за 3 месяца до последней покупки. «Резко упал» — последние 28 дней "
            "к предыдущим 28. Уволенные — по дате увольнения в справочнике менеджеров, клиенты — по CRM."
        ).replace(",", " "),
    }


# --- 7. менеджеры ---------------------------------------------------------------------------------------------


def managers_facts(conn: sqlite3.Connection, p: Period, cfg: dict[str, Any]) -> dict[str, Any]:
    c = cfg["managers"]
    end = dt.date.fromisoformat(p.end)
    wins = [(_d(end - dt.timedelta(days=28 * (i + 1) - 1)), _d(end - dt.timedelta(days=28 * i))) for i in range(4)]
    sel = ", ".join("SUM(CASE WHEN order_date BETWEEN ? AND ? THEN amount ELSE 0 END)" for _ in wins)
    win_params = [d for w in wins for d in w]
    rows = []
    known = {r[0]: r[1] for r in conn.execute("SELECT manager_code, fire_date FROM managers")}
    for code, region, *vals in conn.execute(
        f"SELECT manager_code, MAX(region), {sel} FROM sales WHERE in_revenue = 1 AND order_date BETWEEN ? AND ? "
        "AND manager_code IS NOT NULL AND TRIM(manager_code) <> '' GROUP BY manager_code",
        (*win_params, wins[-1][0], wins[0][1]),
    ):
        last, hist = float(vals[0]), statistics.fmean(float(v) for v in vals[1:])
        fire = known.get(code)
        if fire and fire <= p.end:
            continue  # уволенные — в блоке клиентов
        if code not in known:
            continue  # код вне справочника — проблема данных, не бизнес-вывод (задание 10, п.3)
        if hist - last >= c["drop_rub"] and last <= hist * (1 - c["drop_pct"] / 100):
            rows.append(
                {
                    "manager": f"{MANAGER_PREFIX}{code}",
                    "region": region,
                    "last28": round(last, 2),
                    "avg28": round(hist, 2),
                    "pct": _pct(last, hist),
                    "in_directory": code in known,
                }
            )
    rows.sort(key=lambda x: -(x["avg28"] - x["last28"]))
    return {
        "rows": rows[: int(c["max_lines"])],
        "more": max(0, len(rows) - int(c["max_lines"])),
        "windows": wins,
        "formula": "Последние 28 дней к среднему за 3 предыдущих окна по 28 дней — к своим прошлым месяцам: "
        "плана по менеджерам в данных нет.",
    }


# --- 8. возвраты ----------------------------------------------------------------------------------------------


def returns_facts(conn: sqlite3.Connection, p: Period, cfg: dict[str, Any], db: Path | None) -> dict[str, Any]:
    c = cfg["returns"]
    week = returns_breakdown(date_from=p.week_from, date_to=p.end, db=db)
    pct = week.pct_of_revenue or 0.0
    mon = dt.date.fromisoformat(p.week_from)
    hist = []
    for i in range(1, int(c["history_weeks"]) + 1):
        f = mon - dt.timedelta(days=7 * i)
        t = f + dt.timedelta(days=p.days - 1)
        ret = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM returns WHERE return_date BETWEEN ? AND ?", (_d(f), _d(t))
        ).fetchone()[0]
        rev = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM sales WHERE in_revenue = 1 AND order_date BETWEEN ? AND ?",
            (_d(f), _d(t)),
        ).fetchone()[0]
        if rev > 0 and ret > 0:
            hist.append(ret / rev * 100)
    norm = round(statistics.median(hist), 2) if hist else None
    z = None
    if len(hist) >= 6 and pct > 0:
        logs = [math.log(h) for h in hist]
        med = statistics.median(logs)
        mad = statistics.median(abs(x - med) for x in logs)
        z = round(MAD_K * (math.log(pct) - med) / mad, 1) if mad > 0 else None
    spike = z is not None and z >= c["z_threshold"]
    out: dict[str, Any] = {
        "amount": week.amount,
        "revenue": week.revenue,
        "pct": week.pct_of_revenue,
        "norm_pct": norm,
        "z": z,
        "spike": spike,
        "passports": {"returns": week.passport},
        "questions": {"returns": f"Доля возвратов к выручке с {p.week_from} по {p.end}"},
        "formula": (
            f"Норма — медиана недельной доли возвратов к выручке за {len(hist)} прошлых недель (то же число дней); "
            f"всплеск — модифицированный z в логарифмах ≥ {c['z_threshold']} (как у детектора возвратов, D-55)."
        ),
    }
    if spike:
        for by in ("reason", "client", "manager"):
            r = returns_breakdown(date_from=p.week_from, date_to=p.end, by=by, limit=3, db=db)
            out[f"by_{by}"] = [
                {by: x.get(by), "amount": x["amount"], "share_pct": x.get("share_pct")}
                for x in r.rows
                if x.get(by) != "прочие"
            ]
            out["passports"][f"returns_{by}"] = r.passport
        ids = [int(str(x["client"]).removeprefix(CLIENT_PREFIX)) for x in out["by_client"] if x.get("client")]
        info = _client_info(conn, [i for i in ids if i])
        for x in out["by_client"]:
            cid = str(x.get("client") or "").removeprefix(CLIENT_PREFIX)
            if cid.isdigit():
                x.update({k: v for k, v in info.get(int(cid), {}).items() if k in ("region", "manager")})
        top_reason = out["by_reason"][0]["reason"] if out["by_reason"] else None
        f, t, n = conn.execute(
            "SELECT MIN(s.order_date), MAX(s.order_date), COUNT(DISTINCT r.return_id) FROM returns r "
            "JOIN sales s ON s.order_id = r.order_id WHERE r.return_date BETWEEN ? AND ? AND r.reason_code = ?",
            (p.week_from, p.end, top_reason),
        ).fetchone()
        out["shipments"] = {"reason": top_reason, "order_from": f, "order_to": t, "returns": n}
    return out


# --- 9. проблемы данных ---------------------------------------------------------------------------------------


def data_problems(conn: sqlite3.Connection, p: Period, warn: list[dict[str, Any]]) -> dict[str, Any]:
    months = sorted({p.week_from[:7], p.end[:7], p.month_from[:7]})
    prev_month = _d(_add_months(dt.date.fromisoformat(p.month_from), -1))[:7]
    fixed, it = [], []
    for cls, wh, n, amt, first, values in conn.execute(
        f"SELECT f.class, f.warehouse, SUM(f.rows), SUM(f.amount), "
        f"(SELECT MIN(g.period) FROM dq_findings g WHERE g.class = f.class AND g.warehouse IS f.warehouse), "
        f"GROUP_CONCAT(DISTINCT CASE WHEN f.class = 'unknown_code' THEN f.value END) "
        f"FROM dq_findings f WHERE f.period IN ({','.join('?' * len(months))}) "
        "GROUP BY f.class, f.warehouse ORDER BY SUM(f.amount) DESC",
        months,
    ):
        item = {
            "class": cls,
            "warehouse": wh,
            "rows": int(n or 0),
            "amount": round(float(amt or 0), 2),
            "since": first,
            "recurring": bool(first and first <= prev_month),
            "values": sorted(set((values or "").split(","))) if values else [],
        }
        if cls in AUTO_FIXED:
            fixed.append({**item, "text": AUTO_FIXED[cls]})
        elif cls in TO_IT:
            it.append({**item, "text": TO_IT[cls]})
    return {"months": months, "auto_fixed": fixed, "to_it": it, "warning": warn}


# --- всё вместе -----------------------------------------------------------------------------------------------


@dataclass
class Facts:
    period: Period
    warning: list[dict[str, Any]]
    affected_regions: list[str]
    plan: dict[str, Any]
    changes: dict[str, Any]
    clients: dict[str, Any]
    managers: dict[str, Any]
    returns: dict[str, Any]
    data: dict[str, Any]
    managers_info: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def collect(week: str | None = None, db: Path | None = None, cfg: dict[str, Any] | None = None) -> Facts:
    cfg = cfg or load_summary_config()
    p = week_period(week, db)
    conn = _connect(db or clean_db_path())
    try:
        warn = data_warning(conn, p)
        affected = sorted(_regions_of_warehouses(conn, {w["warehouse"] for w in warn if w["warehouse"]}, p))
        changes = week_changes(conn, p, cfg, db)
        clients = clients_facts(conn, p, cfg)
        managers = managers_facts(conn, p, cfg)
        returns = returns_facts(conn, p, cfg, db)
        data = data_problems(conn, p, warn)
        codes = {str(x.get("manager")) for x in clients["lost"] + clients["new"] + clients["dropped"]}
        codes |= {str(x["manager"]) for x in managers["rows"] + clients["fired"]}
        from kp_analyst.metrics.query import manager_info

        minfo = manager_info(conn, {c for c in codes if c and c != "None"})
    finally:
        conn.close()
    plan = plan_to_date(p, cfg, db)
    conn = _connect(db or clean_db_path())
    try:
        for r in plan["rows"]:
            if r["on_track"] is False or (plan["closed"] and (r["pct_net"] or 0) < 100):
                r["explain"] = explain_region(conn, r["region"], p)
            if r.get("prior_check"):
                r["prior_check"]["detail"] = prior_returns_detail(conn, r["region"], p)
        for x in returns.get("by_reason", []):
            x["info"] = reason_info(conn, x.get("reason"), p)
        for x in clients.get("dropped_all", []):
            if x.get("returned_reason"):
                x["returned_info"] = reason_info(conn, x["returned_reason"], p)
    finally:
        conn.close()
    return Facts(p, warn, affected, plan, changes, clients, managers, returns, data, minfo)
