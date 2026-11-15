"""`query(metric, filters, by, period)` поверх clean.db (S3, F3, F7).

Возвращает только агрегаты (сумма и число строк по группе), клиентов и менеджеров — под псевдонимами
(D-5). У результата есть паспорт: формула, фильтры, период, сколько строк, SQL с параметрами, источник,
оговорки по качеству данных в срезе. SQL собирается только из констант этого модуля, значения — параметрами.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.detectors.gaps import PREFIX as GAP_PREFIX
from kp_analyst.detectors.open_period import PREFIX as OPEN_PREFIX
from kp_analyst.detectors.scale import FIXED_PREFIX
from kp_analyst.etl.build import DEFAULT_OUT, UNKNOWN_REGION
from kp_analyst.etl.normalize import load_dictionaries, norm_key

CLIENT_PREFIX = "client#"
UNKNOWN_CATEGORY = "не определена"
MANAGER_PREFIX = "manager#"
OTHER_GROUP = "прочие"
# Срез возврата (D-61): колонки, которые ETL взял из строки того же товара в заказе (иначе — из заказа)
RETURN_EXPR: dict[str, str] = {
    "region": f"COALESCE(r.region, '{UNKNOWN_REGION}')",
    "client": f"'{CLIENT_PREFIX}' || r.client_id",
    "manager": f"'{MANAGER_PREFIX}' || COALESCE(r.manager_code, '?')",
    "crm_manager": f"'{MANAGER_PREFIX}' || COALESCE((SELECT cl.manager_code FROM clients cl "
    "WHERE cl.client_id = r.client_id), '?')",
    "warehouse": "r.warehouse",
    "channel": f"COALESCE(r.channel, '{UNKNOWN_REGION}')",
    "category": f"COALESCE(r.category, '{UNKNOWN_CATEGORY}')",
    "product": "COALESCE((SELECT p.name FROM products p WHERE p.product_id = r.product_id), 'товар ' || r.product_id)",
    "month": "r.month",
}
RETURN_CATEGORY = RETURN_EXPR["category"]
MAX_LIMIT = 50
KNOWN_MAX = 30  # «какие есть» — список, только если значений не больше
EMPTY_STATUS_NOTE_SHARE = 0.01  # D-20: долю пустого статуса пишем, если она больше 1 %

# Измерение → SQL-выражение над `sales s`. Других измерений нет: модель не может подставить своё.
DIMENSIONS: dict[str, str] = {
    "month": "s.month",
    "region": f"COALESCE(s.region, '{UNKNOWN_REGION}')",
    "warehouse": "s.warehouse",
    # категория товара и канал клиента — после словарей (I-09, D-49); вне словаря — «не определена/не определён»
    "category": f"COALESCE(s.category, '{UNKNOWN_CATEGORY}')",
    "channel": f"COALESCE(s.channel, '{UNKNOWN_REGION}')",
    "client": f"'{CLIENT_PREFIX}' || s.client_id",
    # товар — наименование из справочника номенклатуры (задание 11, п.6: товары в выгрузке есть, ~420 позиций)
    "product": "COALESCE((SELECT p.name FROM products p WHERE p.product_id = s.product_id), 'товар ' || s.product_id)",
    "manager": f"'{MANAGER_PREFIX}' || COALESCE(s.manager_code, '?')",
    # за кем клиент записан в CRM сейчас (может отличаться от менеджера продажи, D-38)
    "crm_manager": f"'{MANAGER_PREFIX}' || COALESCE((SELECT cl.manager_code FROM clients cl "
    "WHERE cl.client_id = s.client_id), '?')",
}
MANAGER_DIMS = ("manager", "crm_manager")
CANON_DIMS = ("region", "warehouse", "category", "channel")  # мало значений — сверка без регистра
FIRED_PREFIX = "Клиенты за уволенным менеджером"
NOT_FOUND_PREFIX = "Не найдено в данных"

DQ_CLASS_TEXT = {
    "duplicate_exact": "дубли строк (исключены из расчёта)",
    "duplicate_conflict": "строки с одним ключом и разным содержимым (оставлена одна)",
    "date_format": "даты не в ISO (приведены)",
    "date_unparsed": "нераспознанные даты (строки без месяца)",
    "client_not_in_crm": "продажи клиентов, которых нет в CRM (регион «не определён»)",
    "unknown_value": "значения не из справочника (регион «не определён»)",
    "unknown_status": "неизвестные статусы (не включены в выручку)",
    "scale_fixed": "исправлен масштаб цены",
    "scale_suspect": "подозрение на масштаб цены (не исправлено)",
    "data_gap": "пропуски в данных (дни склада без строк)",
}
GAP_NEIGHBOURHOOD_DAYS = 35  # склад «продаёт в срез», если срез брал с него в эти дни до и после пропуска


# Находки, из-за которых у продаж не известен регион (в срезе по региону их нельзя ни учесть, ни исключить).
REGION_UNKNOWN_CLASSES = {
    "client_not_in_crm": "Продажи клиентов, которых нет в CRM,",
    "unknown_value": "Продажи с регионом не из справочника",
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
    returns: dict[str, Any] = field(default_factory=dict)
    estimates: list[dict[str, Any]] = field(default_factory=list)  # оценки, не факт (I-03: пропуски в данных)
    cohort: dict[str, Any] | None = None  # когорта клиентов (D-38)
    managers: dict[str, dict[str, Any]] = field(default_factory=dict)  # даты приёма/увольнения (D-38)
    known: dict[str, list[str]] = field(default_factory=dict)  # no_entity: какие значения есть (D-40)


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
    clients: int = 0  # разных клиентов в срезе
    orders: int = 0  # разных заказов в срезе (средний чек, П-14)
    # концентрация по всем группам (не только показанным): сколько крупнейших дают 50 / 80 / 90 % итога (задание 11)
    concentration: dict[str, Any] | None = None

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
    """Формула для человека: названия статусов, без кодов (коды — в SQL паспорта)."""
    st = load_dictionaries().status
    lb = st.labels
    included = lb["shipped"] + (f" и {lb['empty']}" if st.empty_is_revenue else "")
    return (
        f"Сумма продаж по заказам: {included}. Не входят: {lb['cancelled']} и {lb['test']}. "
        "Повторяющиеся строки выгрузки исключены. Возвраты не вычитаются — их сумма показана отдельно. "
        "Средний чек — выручка ÷ число заказов; на клиента — выручка ÷ число клиентов."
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


def _check_date(value: str | None, name: str) -> None:
    if value is None:
        return
    try:
        ok = len(value) == 10 and dt.date.fromisoformat(value).isoformat() == value
    except ValueError:
        ok = False
    if not ok:
        raise QueryError(f"{name}: дата в формате ГГГГ-ММ-ДД, а не {value!r}")


def dates_to_months(
    date_from: str | None, date_to: str | None, month_from: str | None, month_to: str | None
) -> tuple[str | None, str | None]:
    """Период по датам (I-30, I-16) → месяцы, в которые он попадает: по ним работают индекс и месячные оговорки."""
    _check_date(date_from, "date_from")
    _check_date(date_to, "date_to")
    if date_from and date_to and date_from > date_to:
        raise QueryError(f"date_from {date_from} позже date_to {date_to}")
    mf = max(filter(None, [month_from, date_from[:7] if date_from else None]), default=None)
    mt = min(filter(None, [month_to, date_to[:7] if date_to else None]), default=None)
    return mf, mt


@dataclass
class Slice:
    """Условия среза над `sales s`: выручка, период, фильтры. Одни и те же у всех инструментов."""

    where_sql: str
    params: list[Any]
    missing: list[str]  # значения фильтров, которых нет в данных
    flt_where: list[str]  # фильтры без периода (включая когорту)
    flt_params: list[Any]


@dataclass(frozen=True)
class Cohort:
    """Когорта клиентов (D-38): те, кто покупал в срезе `filters` за период — например, «клиенты M14 весной».

    Дальше их выручка считается по всем менеджерам и складам: так видно, ушёл клиент или перешёл к другому.
    """

    filters: dict[str, list[str]]
    month_from: str
    month_to: str

    @classmethod
    def parse(cls, raw: Any) -> Cohort | None:
        if not raw:
            return None
        if not isinstance(raw, dict) or not raw.get("filters"):
            raise QueryError("cohort: {filters: {...}, month_from: ГГГГ-ММ, month_to: ГГГГ-ММ}")
        mf, mt = raw.get("month_from"), raw.get("month_to")
        _check_month(mf, "cohort.month_from")
        _check_month(mt, "cohort.month_to")
        if not mf or not mt or mf > mt:
            raise QueryError("cohort: нужен период month_from..month_to")
        return cls(_normalize_filters(raw["filters"]), mf, mt)

    def as_dict(self) -> dict[str, Any]:
        return {"filters": self.filters, "month_from": self.month_from, "month_to": self.month_to}


def slice_where(
    conn: sqlite3.Connection,
    flt: dict[str, list[str]],
    month_from: str | None,
    month_to: str | None,
    cohort: Cohort | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> Slice:
    where = ["s.in_revenue = 1"]
    params: list[Any] = []
    if date_from:  # по дате заказа (I-30): неделя, месяц к дате
        where.append("s.order_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("s.order_date <= ?")
        params.append(date_to)
    if month_from:
        where.append("s.month >= ?")
        params.append(month_from)
    if month_to:
        where.append("s.month <= ?")
        params.append(month_to)
    missing: list[str] = []
    flt_where: list[str] = []  # фильтры среза без периода — для пропусков в данных (I-03)
    flt_params: list[Any] = []
    for dim, values in list(flt.items()):
        expr = DIMENSIONS[dim]
        if dim in CANON_DIMS:
            # значение без учёта регистра и «ё» → как в данных («бакалея» = «Бакалея», П-22, D-58)
            canon = {norm_key(str(r[0])): r[0] for r in conn.execute(f"SELECT DISTINCT {expr} FROM sales s")}
            values = [canon.get(norm_key(v), v) for v in values]
            flt[dim] = values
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
        flt_where.append(where[-1])
        flt_params.extend(values)
    if cohort:
        cw, cp = ["c.in_revenue = 1", "c.month BETWEEN ? AND ?"], [cohort.month_from, cohort.month_to]
        for dim, values in cohort.filters.items():
            expr = DIMENSIONS[dim].replace("s.", "c.")
            known = {
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT {expr} FROM sales c WHERE {expr} IN ({','.join('?' * len(values))})", values
                )
            }
            missing += [f"cohort.{dim}={v}" for v in values if v not in known]
            cw.append(f"{expr} IN ({','.join('?' * len(values))})")
            cp.extend(values)
        where.append(f"s.client_id IN (SELECT c.client_id FROM sales c WHERE {' AND '.join(cw)})")
        params.extend(cp)
        flt_where.append(where[-1])
        flt_params.extend(cp)
    where_sql = " AND ".join(where)
    return Slice(where_sql, params, missing, flt_where, flt_params)


def manager_info(conn: sqlite3.Connection, codes: set[str]) -> dict[str, dict[str, Any]]:
    """Справочник менеджеров (D-38): manager#КОД → даты приёма/увольнения и сколько клиентов записано в CRM. ФИО нет."""
    raw = sorted(c.removeprefix(MANAGER_PREFIX) for c in codes if c and c.startswith(MANAGER_PREFIX))
    if not raw:
        return {}
    rows = conn.execute(
        f"SELECT manager_code, hire_date, fire_date, fio FROM managers "
        f"WHERE manager_code IN ({','.join('?' * len(raw))})",
        raw,
    ).fetchall()
    crm = dict(
        conn.execute(
            f"SELECT manager_code, COUNT(*) FROM clients WHERE manager_code IN ({','.join('?' * len(raw))}) "
            "GROUP BY manager_code",
            raw,
        ).fetchall()
    )
    return {
        f"{MANAGER_PREFIX}{code}": {
            "hire_date": hire,
            "fire_date": fire,
            "crm_clients": int(crm.get(code, 0)),
            "gender": gender_by_patronymic(fio),  # род для согласования фраз (07 п.4, D-63); ФИО не уходит
        }
        for code, hire, fire, fio in rows
    }


def gender_by_patronymic(fio: Any) -> str | None:
    """Род по отчеству: «-вна/-чна/кызы» → «женский», «-вич/-ич/оглы» → «мужской»; не понять — None."""
    parts = str(fio or "").split()
    if len(parts) < 3:
        return None
    p = parts[2].lower()
    if p.endswith(("вна", "чна", "кызы")):
        return "женский"
    if p.endswith(("вич", "ич", "оглы")):
        return "мужской"
    return None


def months_in(month_from: str, month_to: str) -> int:
    """Число календарных месяцев в периоде (включительно)."""
    return (int(month_to[:4]) - int(month_from[:4])) * 12 + int(month_to[5:7]) - int(month_from[5:7]) + 1


def query(
    metric: str = "revenue",
    *,
    filters: dict[str, Any] | None = None,
    by: list[str] | None = None,
    month_from: str | None = None,
    month_to: str | None = None,
    limit: int = 20,
    db: Path | None = None,
    cohort: Cohort | dict[str, Any] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> QueryResult:
    if metric != "revenue":
        raise QueryError(f"неизвестная метрика: {metric}; есть: revenue")
    by = list(by or [])
    for dim in by:
        if dim not in DIMENSIONS:
            raise QueryError(f"неизвестное измерение: {dim}; есть: {', '.join(DIMENSIONS)}")
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    month_from, month_to = dates_to_months(date_from, date_to, month_from, month_to)
    limit = max(1, min(int(limit), MAX_LIMIT))
    flt = _normalize_filters(filters)
    coh = cohort if isinstance(cohort, Cohort) or cohort is None else Cohort.parse(cohort)

    conn = _connect(db or clean_db_path())
    try:
        sl = slice_where(conn, flt, month_from, month_to, coh, date_from, date_to)
        where_sql, params, missing = sl.where_sql, sl.params, sl.missing
        flt_where, flt_params = sl.flt_where, sl.flt_params

        group_cols = ", ".join(f"{DIMENSIONS[d]} AS {d}" for d in by)
        select = f"{group_cols}, " if by else ""
        group = f" GROUP BY {', '.join(DIMENSIONS[d] for d in by)}" if by else ""
        order = " ORDER BY month" if by == ["month"] else (" ORDER BY revenue DESC" if by else "")
        sql = (
            f"SELECT {select}SUM(s.amount) AS revenue, COUNT(*) AS lines, COUNT(DISTINCT s.client_id) AS clients, "
            "COUNT(DISTINCT s.order_id) AS orders "
            f"FROM sales s WHERE {where_sql}{group}{order}"
        )
        cur = conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        groups = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

        total = sum(float(g["revenue"] or 0.0) for g in groups)
        concentration = _concentration(groups, total) if len(by) == 1 and by != ["month"] else None
        lines = sum(int(g["lines"] or 0) for g in groups)
        rows = groups[:limit]
        if len(groups) > limit:
            rest = groups[limit:]
            other: dict[str, Any] = dict.fromkeys(by, OTHER_GROUP)
            other["revenue"] = sum(float(g["revenue"] or 0.0) for g in rest)
            other["lines"] = sum(int(g["lines"] or 0) for g in rest)
            other["groups_merged"] = len(rest)
            other["clients"] = None  # клиенты групп пересекаются — сумма была бы неверной
            other["orders"] = None
            rows = [*rows, other]
        for r in rows:
            r["revenue"] = round(float(r["revenue"] or 0.0), 2)
            # средний чек (П-14, D-58): выручка / число заказов; на клиента — выручка / число клиентов
            if r.get("orders"):
                r["avg_check"] = round(r["revenue"] / r["orders"], 2)
            if r.get("clients"):
                r["avg_per_client"] = round(r["revenue"] / r["clients"], 2)
        if by == ["month"]:
            _per_day(conn, where_sql, params, rows)
        caveats_pre: list[str] = []
        clients, orders = (
            int(x)
            for x in conn.execute(
                f"SELECT COUNT(DISTINCT s.client_id), COUNT(DISTINCT s.order_id) FROM sales s WHERE {where_sql}",
                params,
            ).fetchone()
        )
        codes = {str(r.get(d)) for r in rows for d in by if d in MANAGER_DIMS}
        codes |= {v for d in MANAGER_DIMS for v in flt.get(d, [])}
        codes |= {v for d in MANAGER_DIMS for v in (coh.filters.get(d, []) if coh else [])}
        managers = manager_info(conn, codes)
        known: dict[str, list[str]] = {}
        for m in missing:  # «Перми нет» — какие значения этого измерения есть (если их немного)
            dim = m.split("=", 1)[0].removeprefix("cohort.")
            vals = [
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT {DIMENSIONS[dim]} FROM sales s WHERE {DIMENSIONS[dim]} IS NOT NULL LIMIT ?",
                    (KNOWN_MAX + 1,),
                )
            ]
            if len(vals) <= KNOWN_MAX:
                known[dim] = sorted(str(v) for v in vals)
        if "crm_manager" in by:
            for r in rows:
                info = managers.get(str(r.get("crm_manager")), {})
                if info.get("fire_date") and r.get("clients"):
                    caveats_pre.append(
                        f"{FIRED_PREFIX}: {r['clients']} клиентов среза в CRM до сих пор записаны за "
                        f"{r['crm_manager']} (увольнение {info['fire_date']}) — их не передали другому менеджеру."
                    )

        cov_min, cov_max = conn.execute("SELECT MIN(month), MAX(month) FROM sales").fetchone()
        meta = dict(conn.execute("SELECT key, value FROM build_meta").fetchall())
        caveats, estimates = _gap_notes(conn, flt_where, flt_params, month_from, month_to)
        caveats = caveats_pre + caveats
        caveats += _caveats(conn, where_sql, params, month_from, month_to, cov_min, cov_max, total, flt)
        open_note = open_period_note(conn, where_sql, params, month_from, month_to, date_from, date_to)
        if open_note:
            caveats.insert(0, open_note)
        last_day = conn.execute("SELECT MAX(order_date) FROM sales").fetchone()[0]
        if date_to and last_day and date_to > last_day:
            d = dt.date.fromisoformat(last_day).strftime("%d.%m.%Y")
            caveats.append(f"Данные заканчиваются {d}; дни после не учтены — период неполный.")
        region_one = flt["region"][0] if len(flt.get("region", [])) == 1 else None
        if not flt or set(flt) <= {"region", "month"}:
            caveats += spike_notes(conn, region_one, month_from, month_to, load_dictionaries().caveat_min_share)
        returns = _returns(conn, flt, month_from, month_to, date_from, date_to)
        prior_note = None if coh else prior_returns_note(conn, flt, date_from or month_from, month_to, date_to, total)
        if prior_note:
            caveats.append(prior_note)
        if total > 0 and returns["amount"]:
            # доля возвратов к выручке того же среза и периода — считает код (I-09, D-49)
            returns["pct_of_revenue"] = round(returns["amount"] / total * 100, 2)
        if coh:
            # возвраты не привязаны к когорте — сумма по срезу без неё ввела бы в заблуждение (D-38)
            returns = {
                "amount": None,
                "count": None,
                "basis": returns.get("basis"),
                "note": "по когорте не считаются",
                "filtered": False,
                "unmatched_count": 0,
                "unmatched_amount": 0.0,
            }
    finally:
        conn.close()

    if missing:
        outcome = "no_entity"
        have = "; ".join(f"есть {d}: {', '.join(v)}" for d, v in known.items())
        caveats.insert(
            0, f"{NOT_FOUND_PREFIX}: {', '.join(missing)}." + (f" {have[0].upper()}{have[1:]}." if have else "")
        )
    elif lines == 0:
        outcome = "no_rows"
    else:
        outcome = "ok"

    sources = json.loads(meta.get("sources", "[]"))
    passport = Passport(
        metric="revenue",
        formula=_revenue_formula(),
        filters=flt,
        period={
            "month_from": month_from,
            "month_to": month_to,
            **({"date_from": date_from} if date_from else {}),
            **({"date_to": date_to} if date_to else {}),
        },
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
        returns=returns,
        estimates=estimates,
        cohort=coh.as_dict() if coh else None,
        managers=managers,
        known=known,
    )
    if returns["unmatched_count"] and returns["filtered"]:
        rub = f"{returns['unmatched_amount']:,.0f}".replace(",", " ")
        caveats.append(
            "Возвраты за период, которые ссылаются на заказы не из выгрузки: "
            f"{returns['unmatched_count']} на {rub} ₽ — "
            "к какому региону, клиенту или складу они относятся, не известно; в сумму возвратов выше не вошли."
        )
    return QueryResult(
        outcome, "revenue", "RUB", round(total, 2), lines, by, rows, passport, clients, orders, concentration
    )


def _concentration(groups: list[dict[str, Any]], total: float) -> dict[str, Any] | None:
    """Сколько крупнейших групп дают 50 / 80 / 90 % итога; доля крупнейшей. Считает код по всем группам (D-29)."""
    vals = sorted((float(g["revenue"] or 0.0) for g in groups), reverse=True)
    vals = [v for v in vals if v > 0]
    if not vals or total <= 0:
        return None
    out: dict[str, Any] = {"groups": len(vals), "top1_share_pct": round(vals[0] / total * 100, 1)}
    acc, i = 0.0, 0
    for share in (50, 80, 90):
        while i < len(vals) and acc < total * share / 100:
            acc += vals[i]
            i += 1
        out[f"groups_for_{share}_pct"] = i
        out[f"groups_for_{share}_pct_share_of_groups"] = round(i / len(vals) * 100, 1)
    return out


def _caveats(
    conn: sqlite3.Connection,
    where_sql: str,
    params: list[Any],
    month_from: str | None,
    month_to: str | None,
    cov_min: str | None,
    cov_max: str | None,
    total: float,
    flt: dict[str, list[str]] | None = None,
) -> list[str]:
    notes: list[str] = []
    by_region = bool(flt and "region" in flt and UNKNOWN_REGION not in flt["region"])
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
    notes.extend(_scale_notes(conn, where_sql, params))
    notes.extend(_slice_dq(conn, where_sql, params, by_region))
    # Остальное — из находок ETL: регион не известен (в срезе по региону эти продажи нельзя ни учесть, ни исключить)
    # и строки без даты (их нельзя отнести ни к одному периоду). Остальные классы — по срезу выше (D-39).
    dq_where, dq_params = ["class IN ('client_not_in_crm', 'unknown_value', 'date_unparsed')"], []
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
        rub = f"{amount:,.0f}".replace(",", " ")
        if cls in REGION_UNKNOWN_CLASSES:
            if by_region:
                # Регион этих продаж не известен: утверждать «на выбранный регион не влияет» нельзя.
                notes.append(
                    f"{REGION_UNKNOWN_CLASSES[cls]} за период — {n} строк на {rub} ₽: регион у них не известен, они "
                    f"могут относиться к любому региону, в том числе к выбранному. Итог может быть больше, до {rub} ₽."
                )
        else:
            notes.append(f"По всей выгрузке: {DQ_CLASS_TEXT.get(cls, cls)} — {n} строк на {rub} ₽.")
    return notes


def _slice_dq(conn: sqlite3.Connection, where_sql: str, params: list[Any], by_region: bool) -> list[str]:
    """Проблемы качества данных в самом срезе (I-14, D-39): по пометкам строк, а не по всей выгрузке."""
    dup_n, dup_amt, conflict, dmy_n, dmy_amt, noreg_n, noreg_amt = conn.execute(
        "SELECT COALESCE(SUM(s.dup_dropped), 0), COALESCE(SUM(s.dup_amount), 0), "
        "COALESCE(SUM(s.dup_conflict > 0), 0), COALESCE(SUM(s.date_dmy), 0), "
        "COALESCE(SUM(CASE WHEN s.date_dmy = 1 THEN s.amount END), 0), "
        "COALESCE(SUM(s.region IS NULL), 0), COALESCE(SUM(CASE WHEN s.region IS NULL THEN s.amount END), 0) "
        f"FROM sales s WHERE {where_sql}",
        params,
    ).fetchone()
    all_status = where_sql.replace("s.in_revenue = 1", "1 = 1", 1)
    unk_n, unk_amt = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(s.amount), 0) FROM sales s WHERE {all_status} AND s.status_class = 'unknown'",
        params,
    ).fetchone()
    notes = []
    if dup_n:
        notes.append(f"В срезе: дубли строк выгрузки исключены — {dup_n} строк на {_rub(dup_amt)} ₽.")
    if conflict:
        notes.append(
            f"В срезе: {conflict} строк с одним ключом и разным содержимым в выгрузке — оставлена одна версия."
        )
    if unk_n:
        notes.append(f"В срезе: {unk_n} строк на {_rub(unk_amt)} ₽ с неизвестным статусом — в выручку не включены.")
    if noreg_n and not by_region:
        notes.append(
            f"В срезе: {noreg_n} строк на {_rub(noreg_amt)} ₽ без региона (клиента нет в CRM или регион не из "
            "справочника) — в итог среза входят, в разбивке по регионам — «не определён»."
        )
    if dmy_n:
        notes.append(f"В срезе: {dmy_n} строк на {_rub(dmy_amt)} ₽ с датой не в ISO — приведены, в расчёте учтены.")
    return notes


def _returns(
    conn: sqlite3.Connection,
    flt: dict[str, list[str]],
    month_from: str | None,
    month_to: str | None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Возвраты в том же срезе, по дате возврата (D-20: отдельной строкой).

    Регион, клиент, менеджер и склад возврата — через его заказ.
    """
    # Срез возврата — по строке того же товара в заказе (D-61): один возврат — одна группа любого измерения
    where, params = ["1 = 1"], []
    if date_from:
        where.append("r.return_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("r.return_date <= ?")
        params.append(date_to)
    if month_from:
        where.append("r.month >= ?")
        params.append(month_from)
    if month_to:
        where.append("r.month <= ?")
        params.append(month_to)
    period_where, period_params = list(where), list(params)
    filtered = False
    for dim, values in flt.items():
        where.append(f"{RETURN_EXPR[dim]} IN ({','.join('?' * len(values))})")
        filtered = filtered or dim != "month"
        params.extend(values)
    base = "FROM returns r"
    count, amount = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(r.amount), 0) {base} WHERE {' AND '.join(where)}", params
    ).fetchone()
    un_count, un_amount = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(r.amount), 0) {base} WHERE {' AND '.join(period_where)} AND r.matched IS NULL",
        period_params,
    ).fetchone()
    reasons = conn.execute(
        f"SELECT COALESCE(r.reason_code, ''), COUNT(*), COALESCE(SUM(r.amount), 0) {base} "
        f"WHERE {' AND '.join(where)} GROUP BY 1 ORDER BY 3 DESC LIMIT 10",
        params,
    ).fetchall()
    return {
        "amount": round(float(amount), 2),
        "count": int(count),
        "by_reason": [{"code": c or "пусто", "count": int(n), "amount": round(float(a), 2)} for c, n, a in reasons],
        "basis": "по дате возврата",
        "note": "не вычтены из выручки",
        "filtered": filtered,
        "unmatched_count": int(un_count),
        "unmatched_amount": round(float(un_amount), 2),
    }


def _date_span(dates: list[str]) -> str:
    """['2026-02-09', …, '2026-02-14'] → «09.02–14.02.2026»; разрывы — через запятую."""
    import datetime as _dt

    days = sorted({_dt.date.fromisoformat(d) for d in dates})
    spans: list[tuple[_dt.date, _dt.date]] = []
    for d in days:
        if spans and (d - spans[-1][1]).days == 1:
            spans[-1] = (spans[-1][0], d)
        else:
            spans.append((d, d))
    out = []
    for a, b in spans:
        out.append(a.strftime("%d.%m.%Y") if a == b else f"{a.strftime('%d.%m')}–{b.strftime('%d.%m.%Y')}")
    return ", ".join(out)


def _dmy(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}"


def open_period_note(
    conn: sqlite3.Connection,
    where_sql: str,
    params: list[Any],
    month_from: str | None,
    month_to: str | None,
    date_from: str | None,
    date_to: str | None,
) -> str | None:
    """Период задевает незакрытый конец выгрузки (задание 13, п.1): сколько выручки среза — в «открытом» статусе."""
    row = conn.execute(
        "SELECT value, note FROM dq_findings WHERE class = 'open_period' ORDER BY period LIMIT 1"
    ).fetchone()
    if not row:
        return None
    status, note = row
    span, share_tail, share_usual = [*note.split("|"), "", ""][:3]
    t_from, t_to = span.split("..")
    p_to = date_to or (f"{month_to}-31" if month_to else "9999-12-31")
    p_from = date_from or (f"{month_from}-01" if month_from else "0000-01-01")
    if p_to < t_from or p_from > t_to:
        return None
    amount, total = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN CAST(s.status AS TEXT) = ? AND s.order_date BETWEEN ? AND ? "
        f"THEN s.amount END), 0), COALESCE(SUM(s.amount), 0) FROM sales s WHERE {where_sql}",
        [status, t_from, t_to, *params],
    ).fetchone()
    if not amount:
        return None
    share = f" — {float(amount) / float(total) * 100:.1f} % выручки периода".replace(".", ",") if total else ""
    return (
        f"{OPEN_PREFIX}: с {_dmy(t_from)} по {_dmy(t_to)} в выгрузке {float(share_tail) * 100:.0f} % строк — в статусе "
        f"с кодом {status} (обычно {float(share_usual) * 100:.0f} %); он копится к концу выгрузки, возвратов по нему "
        "не бывает — "
        f"похоже, это заказы, ещё не отгруженные. В этом срезе на них {_rub(float(amount))} ₽{share}. Последний месяц "
        "не закрыт: сравнивать его с прошлыми рано. Коды статусов в выгрузке не описаны — трактовка выведена из данных."
    )


SPIKE_PREFIX = "Всплеск возвратов"
PRIOR_PREFIX = "Возвраты к отгрузкам другого периода"


def prior_returns_note(
    conn: sqlite3.Connection,
    flt: dict[str, list[str]],
    period_from: str | None,
    month_to: str | None,
    date_to: str | None,
    base: float,
) -> str | None:
    """Возвраты периода к отгрузкам раньше периода (D-72, задание 11, п.7): под вопросом выручка и план того периода.
    Только если их больше доли answer.returns_note_share от выручки среза."""
    if not period_from or base <= 0:
        return None
    start = period_from if len(period_from) == 10 else f"{period_from}-01"
    where, params = ["r.return_date >= ?", "o.od < ?"], [start, start]
    if date_to:
        where.append("r.return_date <= ?")
        params.append(date_to)
    elif month_to:
        where.append("r.month <= ?")
        params.append(month_to)
    for dim, values in flt.items():
        if dim in RETURN_EXPR and dim != "month":
            where.append(f"{RETURN_EXPR[dim]} IN ({','.join('?' * len(values))})")
            params.extend(values)
    orders = "(SELECT order_id, MIN(order_date) AS od FROM sales GROUP BY order_id)"
    amount, first, last, region = conn.execute(
        f"SELECT COALESCE(SUM(r.amount), 0), MIN(o.od), MAX(o.od), "
        f"(SELECT r2.region FROM returns r2 JOIN {orders} o2 ON o2.order_id = r2.order_id "
        f"WHERE r2.return_date >= ? AND o2.od < ? GROUP BY r2.region ORDER BY SUM(r2.amount) DESC LIMIT 1) "
        f"FROM returns r JOIN {orders} o ON o.order_id = r.order_id WHERE {' AND '.join(where)}",
        [start, start, *params],
    ).fetchone()
    if not amount or amount < load_dictionaries().returns_note_share * base:
        return None
    span = first[:7] if first[:7] == last[:7] else f"{first[:7]}..{last[:7]}"
    where_txt = "" if "region" in flt or not region else f", больше всего — {region}"
    return (
        f"{PRIOR_PREFIX}: {_rub(amount)} ₽ возвратов периода относятся к отгрузкам {span}{where_txt} — под "
        "вопросом выручка и выполнение плана того периода."
    )


def spike_notes(
    conn: sqlite3.Connection, region: str | None, month_from: str | None, month_to: str | None, min_share: float
) -> list[str]:
    """Всплески возвратов по коду причины (П-26, D-55) в срезе (регион или вся компания) за период — только
    существенные (доля выручки среза ≥ порога П-9); остальные — только в dq_report."""
    from kp_analyst.detectors.returns_spike import ALL

    rows = conn.execute(
        "SELECT value, period, amount, note FROM dq_findings WHERE class = 'returns_spike' AND warehouse = ? "
        "AND period >= ? AND period <= ? ORDER BY period, amount DESC",
        (region or ALL, month_from or "0000-00", month_to or "9999-99"),
    ).fetchall()
    out = []
    for code, month, amount, note in rows:
        share_s, norm_s, z_s = [*str(note).split("|"), "", "", ""][:3]
        share, norm = float(share_s or 0), float(norm_s or 0)
        if share < min_share:
            continue
        where = f"выручки среза «{region}»" if region else "выручки компании"
        usual = "раньше этот код не встречался" if not z_s else f"обычно {_pct(norm, 2)} %"
        out.append(
            f"{SPIKE_PREFIX}: код причины {code} в {month} — {_rub(float(amount))} ₽, {_pct(share, 1)} % {where} "
            f"({usual}) — выше нормы колебаний по истории, стоит проверить."
        )
    return out


def _scale_notes(conn: sqlite3.Connection, where_sql: str, params: list[Any]) -> list[str]:
    """Поправки масштаба цены в самом срезе (I-02, D-34): человек видит, что число исправлено."""
    notes = []
    rows = conn.execute(
        f"SELECT s.scale_note, s.warehouse, COUNT(*), GROUP_CONCAT(DISTINCT s.order_date), SUM(s.amount) "
        f"FROM sales s WHERE {where_sql} AND s.scale_note IS NOT NULL GROUP BY s.scale_note, s.warehouse",
        params,
    ).fetchall()
    for note, wh, n, dates, amount in rows:
        span = _date_span(str(dates).split(","))
        rub = f"{float(amount or 0):,.0f}".replace(",", " ")
        kind, _, label = str(note).rpartition(" ")
        # Какие города задел сбой (D-51): склад → регион продажи по клиенту; в срезе по городу — только он
        by_city = conn.execute(
            f"SELECT COALESCE(s.region, '{UNKNOWN_REGION}'), COUNT(*), SUM(s.amount) FROM sales s "
            f"WHERE {where_sql} AND s.scale_note = ? AND s.warehouse = ? GROUP BY 1 ORDER BY 3 DESC",
            [*params, note, wh],
        ).fetchall()
        cities = "; по городам: " + ", ".join(
            f"{c} — {k} строк на {float(a or 0):,.0f} ₽".replace(",", " ") for c, k, a in by_city
        )
        days = str(dates).split(",")
        outside = conn.execute(
            f"SELECT COALESCE(s.region, '{UNKNOWN_REGION}'), COUNT(*), SUM(s.amount) FROM sales s "
            "WHERE s.in_revenue = 1 AND s.scale_note = ? AND s.warehouse = ? AND s.order_date BETWEEN ? AND ? "
            f"AND COALESCE(s.region, '{UNKNOWN_REGION}') NOT IN ({','.join('?' * len(by_city))}) "
            "GROUP BY 1 ORDER BY 3 DESC",
            [note, wh, min(days), max(days), *[c for c, _k, _a in by_city]],
        ).fetchall()
        if outside:
            cities += "; тот же сбой вне среза: " + ", ".join(
                f"{c} — {k} строк на {float(a or 0):,.0f} ₽".replace(",", " ") for c, k, a in outside
            )
        if kind == FIXED_PREFIX:
            notes.append(
                f"Исправлен масштаб: {n} строк, склад {wh}, {span}, {label} — в выгрузке цены были "
                f"в {label.removeprefix('×1/')} раз выше обычных для этих товаров. После исправления эти строки "
                f"дают {rub} ₽{cities}."
            )
        else:
            notes.append(
                f"Подозрение на масштаб цены: {n} строк, склад {wh}, {span} — часть цен около "
                f"{label.replace('×1/', '×')} к обычным, но неустойчиво, поэтому не исправлены. Эти строки дают "
                f"{rub} ₽, итог может быть завышен{cities}."
            )
    return notes


def _gap_notes(
    conn: sqlite3.Connection, flt_where: list[str], flt_params: list[Any], month_from: str | None, month_to: str | None
) -> tuple[list[str], list[dict[str, Any]]]:
    """Пропуски в данных в периоде среза (I-03, D-35) и оценка недостающего (D-36).

    Только по складам, с которых срез продаёт. Оценка — код, не модель: выручка среза с этого склада за месяц /
    рабочих дней склада с данными в этом месяце × пропущенных рабочих дней. Это оценка, не факт.
    """
    where, params = ["class = 'data_gap'"], []
    if month_from:
        where.append("period >= ?")
        params.append(month_from)
    if month_to:
        where.append("period <= ?")
        params.append(month_to)
    found = conn.execute(
        f"SELECT warehouse, value, period, CAST(note AS INTEGER) FROM dq_findings WHERE {' AND '.join(where)} "
        "ORDER BY value, warehouse, period",
        params,
    ).fetchall()
    flt_sql = " AND ".join(["1 = 1", *flt_where])
    by_gap: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for wh, span, month, days in found:
        by_gap.setdefault((wh, span), []).append((month, int(days or 0)))
    notes: list[str] = []
    estimates: list[dict[str, Any]] = []
    for (wh, span), months in by_gap.items():
        date_from, _, date_to = str(span).partition("..")
        if flt_where:
            near = conn.execute(
                f"SELECT 1 FROM sales s WHERE {flt_sql} AND s.warehouse = ? "
                "AND s.order_date BETWEEN date(?, ?) AND date(?, ?) LIMIT 1",
                [
                    *flt_params,
                    wh,
                    date_from,
                    f"-{GAP_NEIGHBOURHOOD_DAYS} days",
                    date_to,
                    f"+{GAP_NEIGHBOURHOOD_DAYS} days",
                ],
            ).fetchone()
            if not near:
                continue
        total_days = sum(d for _m, d in months)
        text = (
            f"{GAP_PREFIX}: склад {wh} не выгрузил ни одной продажи {_from_to(date_from, date_to)} "
            f"({total_days} рабочих дн.). Продажи этих дней в итог не вошли — итог занижен."
        )
        for month, missing_days in months:
            est = _gap_estimate(conn, flt_sql, flt_params, wh, month, missing_days)
            if est is None:
                text += f" За {month} оценить нечем: у склада нет ни одного дня с данными в этом месяце."
                continue
            estimates.append(est)
            text += (
                f" Оценка, не факт: за {month} у склада в срезе {_rub(est['revenue_with_data'])} ₽ за "
                f"{est['days_with_data']} рабочих дн. с данными = {_rub(est['per_day'])} ₽ в день; "
                f"× {missing_days} пропущенных дн. ≈ {_rub(est['estimate_missing'])} ₽; "
                f"месяц в срезе полностью ≈ {_rub(est['estimate_month_full'])} ₽."
            )
        notes.append(text)
    return notes, estimates


GAP_ESTIMATE_FORMULA = (
    "выручка среза со склада за месяц / рабочих дней склада с данными в месяце × пропущенных рабочих дней; "
    "месяц полностью = выручка среза за месяц + оценка пропуска"
)


def _gap_estimate(
    conn: sqlite3.Connection, flt_sql: str, flt_params: list[Any], wh: str, month: str, missing_days: int
) -> dict[str, Any] | None:
    worked = conn.execute(
        "SELECT COUNT(DISTINCT order_date) FROM sales WHERE warehouse = ? AND month = ?", (wh, month)
    ).fetchone()[0]
    if not worked:
        return None
    rev_wh, rev_all = conn.execute(
        f"SELECT COALESCE(SUM(CASE WHEN s.warehouse = ? THEN s.amount END), 0), COALESCE(SUM(s.amount), 0) "
        f"FROM sales s WHERE {flt_sql} AND s.in_revenue = 1 AND s.month = ?",
        [wh, *flt_params, month],
    ).fetchone()
    per_day = float(rev_wh) / worked
    missing = per_day * missing_days
    return {
        "kind": "gap_estimate",
        "label": "оценка, не факт",
        "formula": GAP_ESTIMATE_FORMULA,
        "warehouse": wh,
        "month": month,
        "revenue_with_data": round(float(rev_wh), 2),
        "days_with_data": int(worked),
        "per_day": round(per_day, 2),
        "missing_days": missing_days,
        "estimate_missing": round(missing, 2),
        "month_total_with_data": round(float(rev_all), 2),
        "estimate_month_full": round(float(rev_all) + missing, 2),
    }


def _pct(share: float, digits: int) -> str:
    return f"{share * 100:.{digits}f}".replace(".", ",")


def _rub(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ")


def _per_day(conn: sqlite3.Connection, where_sql: str, params: list[Any], rows: list[dict[str, Any]]) -> None:
    """Строки «по месяцам»: дней с продажами в срезе, выручка в день и её изменение к прошлому месяцу (%)."""
    days = dict(
        conn.execute(f"SELECT s.month, COUNT(DISTINCT s.order_date) FROM sales s WHERE {where_sql} GROUP BY 1", params)
    )
    prev: float | None = None
    for r in rows:
        n = days.get(r.get("month"))
        if not n:
            prev = None
            continue
        r["days_with_data"] = int(n)
        r["per_day"] = round(r["revenue"] / n, 2)
        if prev:
            r["per_day_change_pct"] = round((r["per_day"] / prev - 1) * 100, 1)
        prev = r["per_day"]


def _from_to(date_from: str, date_to: str) -> str:
    """'2025-08-04', '2025-08-09' → «04.08–09.08.2025»; через год — обе даты полностью."""
    import datetime as _dt

    a, b = _dt.date.fromisoformat(date_from), _dt.date.fromisoformat(date_to)
    if a.year != b.year:
        return f"{a:%d.%m.%Y}–{b:%d.%m.%Y}"
    return f"{a:%d.%m}–{b:%d.%m.%Y}"
