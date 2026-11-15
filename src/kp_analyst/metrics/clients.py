"""Сколько клиентов (I-09, D-49): однозначного числа нет — код считает по нескольким определениям сразу.

- по признаку активности в CRM (после словаря «да/нет», D-7); сколько написаний у признака и сколько пустых;
- покупали за последние N месяцев данных (выручка D-20): из CRM и коды вне CRM отдельно;
- то же, но один покупатель = один ИНН (карточки-дубли одного ИНН); сам ИНН не выходит из ETL — только ключ;
- расхождения признака CRM с покупками.
Тестовый клиент (все заказы — тестовые, D-20) ни в одно определение не входит. Все числа — код (D-29).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.metrics.query import NOT_FOUND_PREFIX, QueryError, _check_month, _connect, clean_db_path

CLIENT_DIMS = ("region", "channel")
DEFAULT_WINDOWS = (3, 12)
FORMULA = (
    "Клиент из CRM — карточка в справочнике клиентов, кроме тестовых (все заказы — тестовые). «Активен в CRM» — "
    "признак активности = да (все его написания сведены словарём). «Покупал за N месяцев» — есть выручка "
    "(те же правила, что и везде) за последние N месяцев данных. «Уникальных по ИНН» — покупатели, у которых "
    "один ИНН, считаются одним. Срез по региону и каналу — по карточке клиента в CRM."
)


@dataclass
class ClientsResult:
    outcome: str  # ok | no_entity
    filters: dict[str, list[str]]
    data_end: str | None
    crm: dict[str, Any]
    windows: list[dict[str, Any]]
    mismatch: dict[str, Any]
    caveats: list[str]
    passport: dict[str, Any] = field(default_factory=dict)
    new: dict[str, Any] | None = None  # новые клиенты периода: первая покупка и карточка в CRM (задание 11, п.7)

    def payload(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("passport")
        out["formula"] = FORMULA
        return out


def _shift(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1 + n
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def count_clients(
    *,
    filters: dict[str, Any] | None = None,
    windows: list[int] | None = None,
    db: Path | None = None,
    month_from: str | None = None,
    month_to: str | None = None,
) -> ClientsResult:
    _check_month(month_from, "month_from")
    _check_month(month_to, "month_to")
    flt: dict[str, list[str]] = {}
    for dim, v in (filters or {}).items():
        if dim not in CLIENT_DIMS:
            raise QueryError(f"фильтр клиентов {dim!r} не поддержан; есть: {', '.join(CLIENT_DIMS)}")
        flt[dim] = [str(x) for x in (v if isinstance(v, list) else [v])]
    wins = sorted({max(1, min(int(w), 36)) for w in (windows or DEFAULT_WINDOWS)})
    conn = _connect(db or clean_db_path())
    try:
        where, params = ["c.is_test = 0"], []
        missing = []
        for dim, values in flt.items():
            known = {r[0] for r in conn.execute(f"SELECT DISTINCT {dim} FROM clients WHERE {dim} IS NOT NULL")}
            missing += [f"{dim}={v}" for v in values if v not in known]
            where.append(f"c.{dim} IN ({','.join('?' * len(values))})")
            params += values
        if missing:
            have = {
                d: [r[0] for r in conn.execute(f"SELECT DISTINCT {d} FROM clients WHERE {d} IS NOT NULL ORDER BY 1")]
                for d in flt
            }
            return ClientsResult(
                "no_entity",
                flt,
                None,
                {},
                [],
                {},
                [
                    f"{NOT_FOUND_PREFIX}: {', '.join(missing)}. Есть: "
                    + "; ".join(f"{d}: {', '.join(v)}" for d, v in have.items())
                    + "."
                ],
            )
        cw = " AND ".join(where)
        cards, active, inactive, unknown = conn.execute(
            f"SELECT COUNT(*), SUM(c.is_active = 1), SUM(c.is_active = 0), SUM(c.is_active IS NULL) "
            f"FROM clients c WHERE {cw}",
            params,
        ).fetchone()
        spellings = conn.execute(
            f"SELECT COUNT(DISTINCT COALESCE(TRIM(c.is_active_raw), '')) FROM clients c WHERE {cw}", params
        ).fetchone()[0]
        tests = conn.execute("SELECT COUNT(*) FROM clients WHERE is_test = 1").fetchone()[0]
        inn_dups = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT c.inn_key FROM clients c WHERE {cw} AND c.inn_key IS NOT NULL "
            "GROUP BY c.inn_key HAVING COUNT(*) > 1)",
            params,
        ).fetchone()[0]
        data_end = conn.execute("SELECT MAX(month) FROM sales WHERE in_revenue = 1").fetchone()[0]
        new = None
        if month_from or month_to:
            mf, mt = month_from or month_to, month_to or month_from
            first = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(f.rev), 0) FROM (SELECT s.client_id, MIN(s.month) AS m, "
                "SUM(CASE WHEN s.month BETWEEN ? AND ? THEN s.amount ELSE 0 END) AS rev FROM sales s "
                "WHERE s.in_revenue = 1 GROUP BY s.client_id) f JOIN clients c ON c.client_id = f.client_id "
                f"WHERE f.m BETWEEN ? AND ? AND {cw}",
                [mf, mt, mf, mt, *params],
            ).fetchone()
            cards = conn.execute(
                f"SELECT COUNT(*) FROM clients c WHERE {cw} AND substr(c.created_at, 1, 7) BETWEEN ? AND ?",
                [*params, mf, mt],
            ).fetchone()[0]
            new = {
                "month_from": mf,
                "month_to": mt,
                "first_purchase": int(first[0]),
                "first_purchase_revenue": round(float(first[1]), 2),
                "cards_created": int(cards),
            }
        out_windows = []
        mismatch: dict[str, Any] = {}
        for n in wins:
            start = _shift(data_end, -(n - 1))
            sw = "s.in_revenue = 1 AND s.month BETWEEN ? AND ?"
            buyers_crm, buyers_inn = conn.execute(
                f"SELECT COUNT(DISTINCT c.client_id), COUNT(DISTINCT COALESCE(c.inn_key, 'id' || c.client_id)) "
                f"FROM clients c WHERE {cw} AND c.client_id IN (SELECT s.client_id FROM sales s WHERE {sw})",
                [*params, start, data_end],
            ).fetchone()
            # коды покупателей вне CRM: в срез по региону/каналу CRM их не отнести — только без фильтра
            not_in_crm = (
                None
                if flt
                else conn.execute(
                    f"SELECT COUNT(DISTINCT s.client_id) FROM sales s WHERE {sw} "
                    "AND s.client_id NOT IN (SELECT client_id FROM clients)",
                    [start, data_end],
                ).fetchone()[0]
            )
            out_windows.append(
                {
                    "months": n,
                    "month_from": start,
                    "month_to": data_end,
                    "buyers_in_crm": int(buyers_crm),
                    "buyers_unique_inn": int(buyers_inn),
                    "buyers_not_in_crm": not_in_crm,
                }
            )
            if n == wins[0]:
                no_buy, inactive_buy = conn.execute(
                    f"SELECT SUM(c.is_active = 1 AND c.client_id NOT IN (SELECT s.client_id FROM sales s WHERE {sw})), "
                    f"SUM(c.is_active = 0 AND c.client_id IN (SELECT s.client_id FROM sales s WHERE {sw})) "
                    f"FROM clients c WHERE {cw}",
                    [start, data_end, start, data_end, *params],
                ).fetchone()
                mismatch = {
                    "months": n,
                    "active_in_crm_without_purchases": int(no_buy or 0),
                    "inactive_in_crm_with_purchases": int(inactive_buy or 0),
                }
    finally:
        conn.close()
    caveats = []
    if spellings > 2 or unknown:
        caveats.append(
            f"Признак активности в CRM записан {spellings} способами (сведены словарём); у {int(unknown or 0)} "
            "карточек он пустой — они не активные и не неактивные."
        )
    if inn_dups:
        caveats.append(f"{inn_dups} ИНН заведены в CRM больше одного раза — карточек больше, чем покупателей.")
    if tests:
        caveats.append(f"Тестовых клиентов (все заказы тестовые) исключено: {tests}.")
    crm = {
        "cards": int(cards or 0),
        "active": int(active or 0),
        "inactive": int(inactive or 0),
        "unspecified": int(unknown or 0),
        "flag_spellings": int(spellings),
        "inn_with_several_cards": int(inn_dups),
        "test_clients_excluded": int(tests),
    }
    passport = {
        "metric": "clients",
        "formula": FORMULA,
        "filters": flt,
        "by": [],
        "period": {"month_from": out_windows[0]["month_from"], "month_to": data_end},
        "data_coverage": {"month_from": None, "month_to": data_end},
        "total": crm["active"],
        "caveats": caveats,
        "outcome": "ok",
    }
    if new:
        passport["new"] = new
    return ClientsResult("ok", flt, data_end, crm, out_windows, mismatch, caveats, passport, new)
