"""Тоннаж (П-16, D-59): расчётный вес проданного из справочного веса товаров. Числа — код (D-29).

Строка в массовой единице — по множителю к кг; в упаковке — × «Кол-во в коробе» × вес единицы; иначе — × вес
единицы. Вес единицы больше `grams_above` — граммы. Единицы и порог — `config/dictionaries.toml [tonnage]` (D-11).
Количество — после нормализации единиц (I-04). У товаров без веса строки не входят — оговорка с числом и выручкой.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.metrics.query import (
    DIMENSIONS,
    NOT_FOUND_PREFIX,
    QueryError,
    _check_month,
    _connect,
    _normalize_filters,
    clean_db_path,
    slice_where,
)

FORMULA = (
    "Тоннаж расчётный: кг строки = количество в кг (для г, т — по множителю); для упаковки — количество × штук в "
    "коробе × вес единицы; иначе — количество × вес единицы из справочника товаров. Вес единицы больше порога "
    "записан в граммах и переведён в кг. Товары без веса в справочнике в тоннаж не входят. Строки — те же, что в "
    "выручке."
)


@dataclass
class TonnageResult:
    outcome: str
    by: str | None
    filters: dict[str, list[str]]
    period: dict[str, str | None]
    tonnes: float
    rows: list[dict[str, Any]]
    no_weight: dict[str, Any]
    caveats: list[str]
    passport: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("passport")
        out["formula"] = FORMULA
        return out


def _kg_expr(mass: dict[str, float], packs: tuple[str, ...], grams_above: float) -> tuple[str, list[Any]]:
    weight = "(CASE WHEN p.weight IS NULL THEN NULL WHEN p.weight > ? THEN p.weight / 1000.0 ELSE p.weight END)"
    params: list[Any] = []
    parts = []
    for unit, k in mass.items():
        parts.append("WHEN ? THEN s.qty_norm * ?")
        params += [unit, k]
    pack_sql = ""
    if packs:
        pack_sql = (
            f"WHEN s.unit_norm IN ({','.join('?' * len(packs))}) THEN s.qty_norm * COALESCE(p.pack_qty, 1) * {weight} "
        )
    mass_marks = ",".join("?" * len(mass)) or "NULL"
    expr = (
        f"(CASE WHEN s.unit_norm IN ({mass_marks}) THEN (CASE s.unit_norm {' '.join(parts)} END) "
        f"{pack_sql}ELSE s.qty_norm * {weight} END)"
    )
    full_params = [*mass, *params, *([*packs, grams_above] if packs else []), grams_above]
    return expr, full_params


def tonnage(
    *,
    filters: dict[str, Any] | None = None,
    by: str | None = None,
    month_from: str | None = None,
    month_to: str | None = None,
    limit: int = 20,
    db: Path | None = None,
) -> TonnageResult:
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    if by is not None and by not in DIMENSIONS:
        raise QueryError(f"тоннаж по {by!r} не считается; есть: {', '.join(DIMENSIONS)}")
    d = load_dictionaries()
    if not d.mass_units:
        raise QueryError("в конфиге нет единиц для тоннажа ([tonnage])")
    flt = _normalize_filters(filters)
    kg, kg_params = _kg_expr(d.mass_units, d.pack_units, d.weight_grams_above)
    conn = _connect(db or clean_db_path())
    try:
        sl = slice_where(conn, flt, month_from, month_to)
        if sl.missing:
            return TonnageResult(
                "no_entity",
                by,
                flt,
                {"month_from": month_from, "month_to": month_to},
                0.0,
                [],
                {},
                [f"{NOT_FOUND_PREFIX}: {', '.join(sl.missing)}."],
            )
        base = f"FROM sales s LEFT JOIN products p ON p.product_id = s.product_id WHERE {sl.where_sql}"
        group = f"{DIMENSIONS[by]} AS g, " if by else ""
        sql = (
            f"SELECT {group}SUM({kg}) / 1000.0, COUNT(*), SUM(CASE WHEN {kg} IS NULL THEN 1 ELSE 0 END), "
            f"SUM(CASE WHEN {kg} IS NULL THEN s.amount ELSE 0 END) {base}"
            + (" GROUP BY g ORDER BY 2 DESC" if by else "")
        )
        params = [*kg_params, *kg_params, *kg_params, *sl.params]
        got = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    rows = []
    total_t = no_n = 0.0
    no_a = 0.0
    for r in got:
        t, n, nn, na = r[1:] if by else r
        total_t += float(t or 0)
        no_n += int(nn or 0)
        no_a += float(na or 0)
        if by:
            rows.append({by: r[0], "tonnes": round(float(t or 0), 3), "lines": int(n)})
    rows.sort(key=lambda x: -x["tonnes"])
    caveats = []
    if no_n:
        caveats.append(
            f"Тоннаж расчётный, из справочного веса; у {int(no_n)} строк на {f'{no_a:,.0f}'.replace(',', ' ')} ₽ "
            "вес товара в справочнике не указан — они в тоннаж не вошли."
        )
    else:
        caveats.append("Тоннаж расчётный, из справочного веса товаров.")
    period = {"month_from": month_from, "month_to": month_to}
    passport = {
        "metric": "tonnage",
        "formula": FORMULA,
        "filters": flt,
        "by": [by] if by else [],
        "period": period,
        "total": round(total_t, 3),
        "caveats": caveats,
        "outcome": "ok" if got and total_t else "no_rows",
        "sql": sql,
        "params": params,
    }
    return TonnageResult(
        "ok" if total_t else "no_rows",
        by,
        flt,
        period,
        round(total_t, 3),
        rows[:limit],
        {"lines": int(no_n), "amount": round(no_a, 2)},
        caveats,
        passport,
    )
