"""Скидки (задание 13, п.2): средняя скидка по строкам и взвешенная по сумме — после приведения формата.

Скидку часть складов пишет долей (0,025), а не процентами (2,5) — это находка ETL `discount_fraction`, значения уже
приведены (× 100). Если срез задевает такой склад и период, это первая оговорка: падение «сырой» скидки — смена
формата записи, а не бизнес. Средние считает код (D-29): простая — среднее `discount_norm` по строкам выручки,
взвешенная — Σ(сумма строки × скидка) / Σ сумм.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.metrics.query import (
    DIMENSIONS,
    MAX_LIMIT,
    NOT_FOUND_PREFIX,
    QueryError,
    _check_month,
    _connect,
    _normalize_filters,
    clean_db_path,
    dates_to_months,
    slice_where,
)

FORMULA = (
    "Скидка — поле «Скидка, %» строк выручки после приведения формата (доли × 100, находка discount_fraction). "
    "Средняя по строкам — простое среднее; взвешенная — Σ(сумма строки × скидка) / Σ сумм строк (крупные строки "
    "весят больше). Доля строк со скидкой — строки со скидкой > 0. raw_avg_pct — среднее до приведения."
)
FORMAT_PREFIX = "Смена формата скидки"


@dataclass
class DiscountResult:
    outcome: str  # ok | no_entity | no_rows
    by: str | None
    filters: dict[str, list[str]]
    period: dict[str, str | None]
    total: dict[str, Any]
    rows: list[dict[str, Any]]
    caveats: list[str]
    passport: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("passport")
        out["formula"] = FORMULA
        return out


_SEL = (
    "COUNT(*), AVG(s.discount_norm), SUM(s.amount * s.discount_norm) / NULLIF(SUM(s.amount), 0), "
    "AVG(s.discount_pct), SUM(s.discount_norm > 0)"
)


def _stats(n: Any, avg: Any, wavg: Any, raw: Any, with_disc: Any) -> dict[str, Any]:
    return {
        "lines": int(n or 0),
        "avg_pct": round(float(avg), 2) if avg is not None else None,
        "weighted_avg_pct": round(float(wavg), 2) if wavg is not None else None,
        "raw_avg_pct": round(float(raw), 3) if raw is not None else None,
        "lines_with_discount_pct": round(int(with_disc or 0) / int(n) * 100, 1) if n else None,
    }


def discount_stats(
    *,
    filters: dict[str, Any] | None = None,
    by: str | None = None,
    month_from: str | None = None,
    month_to: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 20,
    db: Path | None = None,
) -> DiscountResult:
    if by is not None and by not in DIMENSIONS:
        raise QueryError(f"скидка по {by!r} не считается; есть: {', '.join(DIMENSIONS)}")
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    month_from, month_to = dates_to_months(date_from, date_to, month_from, month_to)
    flt = _normalize_filters(filters)
    limit = max(1, min(int(limit), MAX_LIMIT))
    period = {"month_from": month_from, "month_to": month_to, "date_from": date_from, "date_to": date_to}
    conn = _connect(db or clean_db_path())
    try:
        sl = slice_where(conn, flt, month_from, month_to, None, date_from, date_to)
        if sl.missing:
            return DiscountResult(
                "no_entity", by, flt, period, {}, [], [f"{NOT_FOUND_PREFIX}: {', '.join(sl.missing)}."]
            )
        total = _stats(*conn.execute(f"SELECT {_SEL} FROM sales s WHERE {sl.where_sql}", sl.params).fetchone())
        rows = []
        if by:
            expr = DIMENSIONS[by]
            for g, *vals in conn.execute(
                f"SELECT {expr} AS g, {_SEL} FROM sales s WHERE {sl.where_sql} GROUP BY g ORDER BY 2 DESC LIMIT ?",
                [*sl.params, limit],
            ):
                rows.append({by: g, **_stats(*vals)})
        # известная смена формата в срезе — первой оговоркой (сбой данных, а не бизнес)
        caveats = []
        for wh, first, last, n in conn.execute(
            "SELECT warehouse, MIN(period), MAX(period), SUM(rows) FROM dq_findings WHERE class = 'discount_fraction' "
            "AND (? IS NULL OR period >= ?) AND (? IS NULL OR period <= ?) GROUP BY warehouse",
            (month_from, month_from, month_to, month_to),
        ):
            in_slice = conn.execute(
                f"SELECT COUNT(*) FROM sales s WHERE {sl.where_sql} AND s.warehouse = ? AND s.month BETWEEN ? AND ?",
                [*sl.params, wh, first, last],
            ).fetchone()[0]
            if in_slice:
                caveats.append(
                    f"{FORMAT_PREFIX}: склад {wh} с {first} пишет скидку долей (0,025), а не процентами (2,5) — "
                    f"{n} строк за {first}..{last}. Это смена формата записи, а не бизнес: значения приведены "
                    "(× 100); падение «сырой» средней скидки (raw_avg_pct) — из-за формата."
                )
    finally:
        conn.close()
    outcome = "ok" if total["lines"] else "no_rows"
    passport = {
        "metric": "discount",
        "formula": FORMULA,
        "filters": flt,
        "by": [by] if by else [],
        "period": {k: v for k, v in period.items() if v},
        "total": total.get("weighted_avg_pct"),
        "caveats": caveats,
        "outcome": outcome,
        "sql": f"SELECT {_SEL} FROM sales s WHERE {sl.where_sql}",
        "params": sl.params,
    }
    return DiscountResult(outcome, by, flt, period, total, rows, caveats, passport)
