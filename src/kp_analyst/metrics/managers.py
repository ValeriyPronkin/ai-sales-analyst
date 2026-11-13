"""Справочник менеджеров (D-51): сколько работает сейчас — по справочнику, кодом (D-29).

«Сейчас работает» — в справочнике нет даты увольнения или она позже последнего дня данных. Уволенные — отдельно,
с датой. Коды, которые есть в продажах или CRM, но нет в справочнике (I-05), — отдельным списком: их нельзя
отнести ни к работающим, ни к уволенным. Менеджеры — под псевдонимом manager#КОД, без ФИО и телефонов (D-38).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.metrics.query import (
    MANAGER_PREFIX,
    NOT_FOUND_PREFIX,
    QueryError,
    _connect,
    clean_db_path,
    gender_by_patronymic,
)

FORMULA = (
    "Работает — в справочнике менеджеров нет даты увольнения или она позже последнего дня продаж в выгрузке. "
    "Регион — из справочника менеджеров (после словаря регионов). Продажи и клиенты в CRM — по коду менеджера."
)


@dataclass
class ManagersResult:
    outcome: str  # ok | no_entity
    filters: dict[str, list[str]]
    as_of: str | None
    working: int
    fired: int
    rows: list[dict[str, Any]]
    not_in_directory: list[dict[str, Any]]
    caveats: list[str]
    passport: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("passport")
        out["formula"] = FORMULA
        return out


def list_managers(*, filters: dict[str, Any] | None = None, db: Path | None = None) -> ManagersResult:
    flt: dict[str, list[str]] = {}
    for dim, v in (filters or {}).items():
        if dim != "region":
            raise QueryError(f"фильтр менеджеров {dim!r} не поддержан; есть: region")
        flt[dim] = [str(x) for x in (v if isinstance(v, list) else [v])]
    conn = _connect(db or clean_db_path())
    try:
        as_of = conn.execute("SELECT MAX(order_date) FROM sales").fetchone()[0]
        regions = [
            r[0] for r in conn.execute("SELECT DISTINCT region FROM managers WHERE region IS NOT NULL ORDER BY 1")
        ]
        missing = [v for v in flt.get("region", []) if v not in regions]
        if missing:
            return ManagersResult(
                "no_entity",
                flt,
                as_of,
                0,
                0,
                [],
                [],
                [f"{NOT_FOUND_PREFIX}: region={', '.join(missing)}. Есть: {', '.join(regions)}."],
            )
        where, params = "1 = 1", []
        if flt:
            where = f"m.region IN ({','.join('?' * len(flt['region']))})"
            params = flt["region"]
        rows = conn.execute(
            f"""SELECT m.manager_code, m.region, m.hire_date, m.fire_date, m.fio,
                       (SELECT COUNT(*) FROM sales s WHERE s.manager_code = m.manager_code AND s.in_revenue = 1),
                       (SELECT MAX(s.month) FROM sales s WHERE s.manager_code = m.manager_code AND s.in_revenue = 1),
                       (SELECT COUNT(*) FROM clients c WHERE c.manager_code = m.manager_code)
                FROM managers m WHERE {where} ORDER BY m.manager_code""",
            params,
        ).fetchall()
        # коды вне справочника: в продажах региона (по клиенту) или в CRM региона
        region_sql = "" if not flt else f" AND s.region IN ({','.join('?' * len(flt['region']))})"
        crm_sql = "" if not flt else f" AND c.region IN ({','.join('?' * len(flt['region']))})"
        outside = conn.execute(
            f"""SELECT code, SUM(lines), SUM(crm) FROM (
                    SELECT s.manager_code AS code, COUNT(*) AS lines, 0 AS crm FROM sales s
                    WHERE s.in_revenue = 1 AND s.manager_code IS NOT NULL AND TRIM(s.manager_code) <> ''
                      AND s.manager_code NOT IN (SELECT manager_code FROM managers){region_sql}
                    GROUP BY s.manager_code
                    UNION ALL
                    SELECT c.manager_code, 0, COUNT(*) FROM clients c
                    WHERE c.manager_code IS NOT NULL AND TRIM(c.manager_code) <> ''
                      AND c.manager_code NOT IN (SELECT manager_code FROM managers){crm_sql}
                    GROUP BY c.manager_code
                ) GROUP BY code ORDER BY code""",
            [*params, *params],
        ).fetchall()
    finally:
        conn.close()
    out_rows = []
    for code, region, hire, fire, fio, lines, last, crm in rows:
        working = not fire or (as_of is not None and str(fire) > str(as_of))
        out_rows.append(
            {
                "manager": f"{MANAGER_PREFIX}{code}",
                "region": region,
                "working": working,
                "gender": gender_by_patronymic(fio),
                "hire_date": hire,
                "fire_date": fire or None,
                "sales_lines": int(lines),
                "last_sale_month": last,
                "crm_clients": int(crm),
            }
        )
    not_in_dir = [
        {"manager": f"{MANAGER_PREFIX}{code}", "sales_lines": int(lines), "crm_clients": int(crm)}
        for code, lines, crm in outside
    ]
    caveats = []
    if not_in_dir:
        caveats.append(
            "Коды менеджеров, которых нет в справочнике, но есть в продажах или CRM: "
            + ", ".join(str(x["manager"]) for x in not_in_dir)
            + " — работает ли такой менеджер, по выгрузке не сказать."
        )
    working_n = sum(1 for r in out_rows if r["working"])
    passport = {
        "metric": "managers",
        "formula": FORMULA,
        "filters": flt,
        "by": [],
        "period": {"month_from": None, "month_to": as_of[:7] if as_of else None},
        "total": working_n,
        "caveats": caveats,
        "outcome": "ok",
    }
    return ManagersResult(
        "ok", flt, as_of, working_n, len(out_rows) - working_n, out_rows, not_in_dir, caveats, passport
    )
