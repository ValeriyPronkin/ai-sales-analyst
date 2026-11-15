"""Полнота выгрузки (задание 11, п.6): «филиал полностью загружен?», «не доехала половина недели?».

Ответ — по складам среза (склады, через которые идёт ≥ 20 % выручки филиала за 8 недель до периода): какие рабочие
дни периода загружены, каких нет (пропуски — детектор D-35), последний день данных склада и строк в день против
обычного — среднего того же дня недели за 4 прошлые недели. Это проверка выгрузки, а не продаж: мало строк при всех
загруженных днях — продажи, а не сбой. Всё считает код (D-29).
"""

from __future__ import annotations

import datetime as dt
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.detectors.gaps import WORKDAY_SHARE, find_gaps
from kp_analyst.metrics.query import (
    NOT_FOUND_PREFIX,
    QueryError,
    _connect,
    clean_db_path,
    dates_to_months,
)

FORMULA = (
    "Склады филиала — через которые шло ≥ 20 % его выручки за 8 недель до периода. Рабочий день — день, в который "
    "склад обычно отгружает (детектор пропусков: воскресенье и общие выходные — не пропуск). «Загружен» — в этот "
    "день у склада есть строки. Строк против обычного — к среднему того же дня недели за 4 прошлые недели "
    "(все филиалы склада)."
)


@dataclass
class CompletenessResult:
    outcome: str  # ok | no_entity
    filters: dict[str, list[str]]
    period: dict[str, str | None]
    data_last_day: str | None
    warehouses: list[dict[str, Any]]
    complete: bool
    caveats: list[str]
    passport: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("passport")
        out["formula"] = FORMULA
        return out


def completeness(
    *,
    filters: dict[str, Any] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Path | None = None,
) -> CompletenessResult:
    flt: dict[str, list[str]] = {}
    for dim, v in (filters or {}).items():
        if dim not in ("region", "warehouse"):
            raise QueryError(f"полнота выгрузки по {dim!r} не считается; есть: region, warehouse")
        flt[dim] = [str(x) for x in (v if isinstance(v, list) else [v])]
    conn = _connect(db or clean_db_path())
    try:
        last = conn.execute("SELECT MAX(order_date) FROM sales").fetchone()[0]
        d_to = date_to or last
        d_from = date_from or (dt.date.fromisoformat(d_to) - dt.timedelta(days=6)).isoformat()
        dates_to_months(d_from, d_to, None, None)
        hist_from = (dt.date.fromisoformat(d_from) - dt.timedelta(days=56)).isoformat()
        hist_to = (dt.date.fromisoformat(d_from) - dt.timedelta(days=1)).isoformat()
        whs: list[str] = list(flt.get("warehouse", []))
        for region in flt.get("region", []):
            total = conn.execute(
                "SELECT SUM(amount) FROM sales WHERE in_revenue = 1 AND region = ? AND order_date BETWEEN ? AND ?",
                (region, hist_from, hist_to),
            ).fetchone()[0]
            if not total:
                return CompletenessResult(
                    "no_entity",
                    flt,
                    {"date_from": d_from, "date_to": d_to},
                    last,
                    [],
                    False,
                    [f"{NOT_FOUND_PREFIX}: region={region} (нет продаж за 8 недель до периода)."],
                )
            for w, a in conn.execute(
                "SELECT warehouse, SUM(amount) FROM sales WHERE in_revenue = 1 AND region = ? AND order_date "
                "BETWEEN ? AND ? AND warehouse IS NOT NULL GROUP BY warehouse",
                (region, hist_from, hist_to),
            ):
                if a / total >= 0.2 and w not in whs:
                    whs.append(w)
        if not whs:
            whs = [r[0] for r in conn.execute("SELECT DISTINCT warehouse FROM sales WHERE warehouse IS NOT NULL")]
        # рабочие дни — по детектору пропусков: строим ряд склад × день за 8 недель до периода и сам период
        rows = conn.execute(
            "SELECT DISTINCT warehouse, order_date FROM sales WHERE order_date BETWEEN ? AND ? "
            "AND warehouse IS NOT NULL",
            (hist_from, d_to),
        ).fetchall()
        gaps = [g for g in find_gaps({"warehouse": w, "order_date": d} for w, d in rows) if g.warehouse in whs]
        company_days = sorted(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT order_date FROM sales WHERE order_date BETWEEN ? AND ?", (d_from, d_to)
            )
        )
        out = []
        for w in sorted(whs):
            days = {
                d: int(n)
                for d, n in conn.execute(
                    "SELECT order_date, COUNT(*) FROM sales WHERE warehouse = ? AND order_date BETWEEN ? AND ? "
                    "GROUP BY order_date",
                    (w, d_from, d_to),
                )
            }
            # рабочие дни недели склада — те, в которые он отгружал хотя бы в половине недель истории (как у
            # детектора пропусков): воскресенье без строк — выходной, а не пропуск
            hist_days = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT order_date FROM sales WHERE warehouse = ? AND order_date BETWEEN ? AND ?",
                    (w, hist_from, hist_to),
                )
            ]
            weeks = max(1, len({dt.date.fromisoformat(x).isocalendar()[:2] for x in hist_days}))
            by_wd: dict[int, int] = {}
            for x in hist_days:
                wd = dt.date.fromisoformat(x).weekday()
                by_wd[wd] = by_wd.get(wd, 0) + 1
            workdays = {wd for wd, n in by_wd.items() if n >= WORKDAY_SHARE * weeks} or set(range(7))
            expected = [d for d in company_days if dt.date.fromisoformat(d).weekday() in workdays]
            missing = [d for d in expected if d not in days]
            ratios = []
            for d, n in days.items():
                same = [(dt.date.fromisoformat(d) - dt.timedelta(days=7 * i)).isoformat() for i in range(1, 5)]
                hist = [
                    conn.execute(
                        "SELECT COUNT(*) FROM sales WHERE warehouse = ? AND order_date = ?", (w, x)
                    ).fetchone()[0]
                    for x in same
                ]
                base = statistics.fmean(hist) if hist else 0
                if base:
                    ratios.append(n / base)
            w_last = conn.execute("SELECT MAX(order_date) FROM sales WHERE warehouse = ?", (w,)).fetchone()[0]
            out.append(
                {
                    "warehouse": w,
                    "days_with_data": len(days),
                    "days_expected": len(expected),
                    "missing_days": missing,
                    "gaps": [
                        {"date_from": g.date_from, "date_to": g.date_to, "days": g.days}
                        for g in gaps
                        if g.date_to >= d_from and g.date_from <= d_to
                    ],
                    "last_day": w_last,
                    "lines": sum(days.values()),
                    "lines_vs_usual_pct": round(statistics.fmean(ratios) * 100, 1) if ratios else None,
                }
            )
    finally:
        conn.close()
    complete = all(not x["missing_days"] and not x["gaps"] for x in out)
    caveats = []
    for x in out:
        if x["missing_days"] or x["gaps"]:
            caveats.append(
                f"Склад {x['warehouse']}: нет строк за {', '.join(x['missing_days']) or 'часть дней'} — цифры "
                "периода занижены, это сбой выгрузки, а не продаж."
            )
    passport = {
        "metric": "completeness",
        "formula": FORMULA,
        "filters": flt,
        "by": ["warehouse"],
        "period": {"date_from": d_from, "date_to": d_to},
        "total": sum(x["lines"] for x in out),
        "caveats": caveats,
        "outcome": "ok",
    }
    return CompletenessResult("ok", flt, {"date_from": d_from, "date_to": d_to}, last, out, complete, caveats, passport)
