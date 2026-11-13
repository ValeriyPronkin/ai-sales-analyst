"""`query(metric, filters, by, period)` поверх clean.db (S3, F3, F7).

Возвращает только агрегаты (сумма и число строк по группе), клиентов и менеджеров — под псевдонимами
(D-5). У результата есть паспорт: формула, фильтры, период, сколько строк, SQL с параметрами, источник,
оговорки по качеству данных в срезе. SQL собирается только из констант этого модуля, значения — параметрами.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.etl.build import DEFAULT_OUT, UNKNOWN_REGION
from kp_analyst.etl.normalize import load_dictionaries

CLIENT_PREFIX = "client#"
MANAGER_PREFIX = "manager#"
OTHER_GROUP = "прочие"
MAX_LIMIT = 50
EMPTY_STATUS_NOTE_SHARE = 0.01  # D-20: долю пустого статуса пишем, если она больше 1 %

# Измерение → SQL-выражение над `sales s`. Других измерений нет: модель не может подставить своё.
DIMENSIONS: dict[str, str] = {
    "month": "s.month",
    "region": f"COALESCE(s.region, '{UNKNOWN_REGION}')",
    "warehouse": "s.warehouse",
    "client": f"'{CLIENT_PREFIX}' || s.client_id",
    "manager": f"'{MANAGER_PREFIX}' || COALESCE(s.manager_code, '?')",
}

DQ_CLASS_TEXT = {
    "duplicate_exact": "дубли строк (исключены из расчёта)",
    "duplicate_conflict": "строки с одним ключом и разным содержимым (оставлена одна)",
    "date_format": "даты не в ISO (приведены)",
    "date_unparsed": "нераспознанные даты (строки без месяца)",
    "client_not_in_crm": "продажи клиентов, которых нет в CRM (регион «не определён»)",
    "unknown_value": "значения не из справочника (регион «не определён»)",
    "unknown_status": "неизвестные статусы (не включены в выручку)",
}


class QueryError(ValueError):
    """Запрос нельзя выполнить: неизвестная метрика, измерение или период."""


@dataclass
class Passport:
    metric: str
    formula: str
    filters: dict[str, list[str]]
    period: dict[str, str | None]
    data_coverage: dict[str, str | None]
    lines: int
    groups: int
    sql: str
    params: list[Any]
    source: dict[str, Any]
    caveats: list[str] = field(default_factory=list)


@dataclass
class QueryResult:
    outcome: str  # ok | no_rows | no_entity
    metric: str
    unit: str
    total: float
    lines: int
    by: list[str]
    rows: list[dict[str, Any]]
    passport: Passport

    def to_llm_payload(self) -> dict[str, Any]:
        """То, что уходит в LLM: агрегаты и паспорт. Строк данных здесь нет по построению."""
        return asdict(self)


def clean_db_path() -> Path:
    return Path(os.environ.get("KP_CLEAN_DB", str(DEFAULT_OUT)))


def _connect(db: Path) -> sqlite3.Connection:
    if not db.exists():
        raise QueryError(f"нет {db}: сначала `make build`")
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _revenue_formula() -> str:
    st = load_dictionaries().status
    codes = ", ".join(str(c) for c in sorted(st.shipped))
    empty = " и пустой" if st.empty_is_revenue else ""
    return (
        f"Сумма поля amount по строкам заказов со статусами {codes}{empty}; отмены и тестовые не входят; "
        "возвраты не вычитаются (показываются отдельно); дубли строк исключены (D-20)."
    )


def _normalize_filters(filters: dict[str, Any] | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for dim, value in (filters or {}).items():
        if dim not in DIMENSIONS:
            raise QueryError(f"неизвестное измерение фильтра: {dim}; есть: {', '.join(DIMENSIONS)}")
        values = value if isinstance(value, list) else [value]
        out[dim] = [str(v) for v in values]
    return out


def _check_month(value: str | None, name: str) -> None:
    if value is None:
        return
    if len(value) != 7 or value[4] != "-" or not (value[:4] + value[5:]).isdigit():
        raise QueryError(f"{name}: месяц в формате ГГГГ-ММ, а не {value!r}")


def query(
    metric: str = "revenue",
    *,
    filters: dict[str, Any] | None = None,
    by: list[str] | None = None,
    month_from: str | None = None,
    month_to: str | None = None,
    limit: int = 20,
    db: Path | None = None,
) -> QueryResult:
    if metric != "revenue":
        raise QueryError(f"неизвестная метрика: {metric}; есть: revenue")
    by = list(by or [])
    for dim in by:
        if dim not in DIMENSIONS:
            raise QueryError(f"неизвестное измерение: {dim}; есть: {', '.join(DIMENSIONS)}")
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    limit = max(1, min(int(limit), MAX_LIMIT))
    flt = _normalize_filters(filters)

    conn = _connect(db or clean_db_path())
    try:
        where = ["s.in_revenue = 1"]
        params: list[Any] = []
        if month_from:
            where.append("s.month >= ?")
            params.append(month_from)
        if month_to:
            where.append("s.month <= ?")
            params.append(month_to)
        missing: list[str] = []
        for dim, values in flt.items():
            expr = DIMENSIONS[dim]
            known = {
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT {expr} FROM sales s WHERE {expr} IN ({','.join('?' * len(values))})",
                    values,
                )
            }
            missing += [f"{dim}={v}" for v in values if v not in known]
            where.append(f"{expr} IN ({','.join('?' * len(values))})")
            params.extend(values)
        where_sql = " AND ".join(where)

        group_cols = ", ".join(f"{DIMENSIONS[d]} AS {d}" for d in by)
        select = f"{group_cols}, " if by else ""
        group = f" GROUP BY {', '.join(DIMENSIONS[d] for d in by)}" if by else ""
        order = " ORDER BY month" if by == ["month"] else (" ORDER BY revenue DESC" if by else "")
        sql = f"SELECT {select}SUM(s.amount) AS revenue, COUNT(*) AS lines FROM sales s WHERE {where_sql}{group}{order}"
        cur = conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        groups = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

        total = sum(float(g["revenue"] or 0.0) for g in groups)
        lines = sum(int(g["lines"] or 0) for g in groups)
        rows = groups[:limit]
        if len(groups) > limit:
            rest = groups[limit:]
            other: dict[str, Any] = dict.fromkeys(by, OTHER_GROUP)
            other["revenue"] = sum(float(g["revenue"] or 0.0) for g in rest)
            other["lines"] = sum(int(g["lines"] or 0) for g in rest)
            other["groups_merged"] = len(rest)
            rows = [*rows, other]
        for r in rows:
            r["revenue"] = round(float(r["revenue"] or 0.0), 2)

        cov_min, cov_max = conn.execute("SELECT MIN(month), MAX(month) FROM sales").fetchone()
        meta = dict(conn.execute("SELECT key, value FROM build_meta").fetchall())
        caveats = _caveats(conn, where_sql, params, month_from, month_to, cov_min, cov_max, total)
    finally:
        conn.close()

    if missing:
        outcome = "no_entity"
        caveats.insert(0, f"Не найдено в данных: {', '.join(missing)}.")
    elif lines == 0:
        outcome = "no_rows"
    else:
        outcome = "ok"

    sources = json.loads(meta.get("sources", "[]"))
    passport = Passport(
        metric="revenue",
        formula=_revenue_formula(),
        filters=flt,
        period={"month_from": month_from, "month_to": month_to},
        data_coverage={"month_from": cov_min, "month_to": cov_max},
        lines=lines,
        groups=len(groups),
        sql=sql,
        params=params,
        source={
            "db": "clean.db",
            "built_at": meta.get("built_at"),
            "exports": [{"file": s["file"], "sha256": s["sha256"][:12]} for s in sources],
        },
        caveats=caveats,
    )
    return QueryResult(outcome, "revenue", "RUB", round(total, 2), lines, by, rows, passport)


def _caveats(
    conn: sqlite3.Connection,
    where_sql: str,
    params: list[Any],
    month_from: str | None,
    month_to: str | None,
    cov_min: str | None,
    cov_max: str | None,
    total: float,
) -> list[str]:
    notes: list[str] = []
    if cov_min and month_from and month_from < cov_min:
        notes.append(f"Данные начинаются с {cov_min}; более ранние месяцы не учтены.")
    if cov_max and month_to and month_to > cov_max:
        notes.append(f"Данные заканчиваются {cov_max}; более поздние месяцы не учтены.")
    if total > 0:
        empty = conn.execute(
            f"SELECT COALESCE(SUM(s.amount), 0) FROM sales s WHERE {where_sql} AND s.status_class = 'empty'",
            params,
        ).fetchone()[0]
        share = float(empty) / total
        if share > EMPTY_STATUS_NOTE_SHARE:
            notes.append(
                f"{share:.1%} суммы — строки с пустым статусом; считаем их отгрузками (D-20, уточняется у ИТ)."
            )
    dq_where, dq_params = ["1 = 1"], []
    if month_from:
        dq_where.append("(period IS NULL OR period >= ?)")
        dq_params.append(month_from)
    if month_to:
        dq_where.append("(period IS NULL OR period <= ?)")
        dq_params.append(month_to)
    for cls, n, amount in conn.execute(
        f"SELECT class, SUM(rows), SUM(amount) FROM dq_findings WHERE {' AND '.join(dq_where)} "
        "GROUP BY class ORDER BY SUM(amount) DESC",
        dq_params,
    ):
        text = DQ_CLASS_TEXT.get(cls, cls)
        rub = f"{amount:,.0f}".replace(",", " ")
        notes.append(f"В периоде по всей выгрузке: {text} — {n} строк на {rub} ₽.")
    return notes
