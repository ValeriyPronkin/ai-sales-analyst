"""Отчёт о незнакомых и висячих значениях (I-05, D-7): что, сколько строк, на сколько ₽, доля выручки, подсказка.

    uv run python -m kp_analyst.etl.dq_report [--db build/clean.db]

Читает только находки `dq_findings` и итог выручки из clean.db — строк данных в отчёте нет.
"""

from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from kp_analyst.etl.build import DEFAULT_OUT
from kp_analyst.etl.normalize import load_dictionaries

CLASSES = {
    "unknown_value": "значение не из словаря",
    "unknown_code": "код вне справочника",
    "empty_code": "пустой код",
    "client_not_in_crm": "клиента нет в CRM",
}


@dataclass(frozen=True)
class Item:
    cls: str
    field: str
    value: str
    rows: int
    amount: float
    share_pct: float
    hint: str


def report(db: Path = DEFAULT_OUT) -> list[Item]:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        (total,) = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM sales WHERE in_revenue = 1").fetchone()
        rows = conn.execute(
            f"SELECT class, field, COALESCE(value, ''), SUM(rows), SUM(amount), COALESCE(MAX(note), '') "
            f"FROM dq_findings WHERE class IN ({','.join('?' * len(CLASSES))}) "
            "GROUP BY class, field, value ORDER BY SUM(amount) DESC, SUM(rows) DESC",
            list(CLASSES),
        ).fetchall()
    finally:
        conn.close()
    return [
        Item(cls, fld, val, int(n), round(amt, 2), round(amt / total * 100, 3) if total else 0.0, note)
        for cls, fld, val, n, amt, note in rows
    ]


@dataclass(frozen=True)
class SpikeItem:
    slice: str
    code: str
    month: str
    rows: int
    amount: float
    share: float  # доля выручки среза за месяц
    norm: float
    z: float | None
    in_answer: bool  # дороже порога ответа (П-9) — называется в ответе; нет — только здесь
    candidate: bool = False  # только линейная (чувствительная) модель — «кандидат, проверить» (D-62)


SUMMARY_LABELS = {
    "duplicate_exact": "дубли строк (исключены)",
    "duplicate_conflict": "один ключ строки, разное содержимое (оставлена одна)",
    "date_format": "даты не в ISO (приведены)",
    "scale_fixed": "сбой масштаба цены (исправлен)",
    "scale_suspect": "подозрение на масштаб цены (не исправлено)",
    "data_gap": "пропуски выгрузки (дни склада без строк)",
    "unit_converted": "строки не в единице каталога (переведены)",
    "discount_fraction": "скидка долями, а не % (переведена)",
    "unknown_status": "неизвестный статус (не в выручке)",
    "plan_versions": "несколько версий плана в месяце",
    "plan_unparsed": "нераспознанные строки плана",
    **CLASSES,
    "returns_spike": "всплеск возвратов (в ответах)",
    "open_period": "период не закрыт: в конце выгрузки копится «открытый» статус (в ответах)",
    "returns_spike_candidate": "всплеск возвратов — кандидат, проверить",
}


NOT_REVENUE = {
    "scale_fixed": "снято завышение",
    "scale_suspect": "возможное завышение",
    "returns_spike": "возвратов",
    "returns_spike_candidate": "возвратов",
}


def summary(db: Path = DEFAULT_OUT) -> list[tuple[str, str, int, float, float, int]]:
    """Все классы находок сборки: строк, сумма, доля выручки — сводка в начале отчёта."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        (total,) = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM sales WHERE in_revenue = 1").fetchone()
        rows = conn.execute(
            "SELECT class, SUM(rows), SUM(amount), COUNT(*) FROM dq_findings GROUP BY class ORDER BY SUM(rows) DESC"
        ).fetchall()
    finally:
        conn.close()
    return [
        (
            c,
            SUMMARY_LABELS.get(c, c),
            int(n or 0),
            float(a or 0),
            float(a or 0) / total * 100 if total else 0.0,
            int(k),
        )
        for c, n, a, k in rows
    ]


def spikes(db: Path = DEFAULT_OUT, min_share: float | None = None) -> list[SpikeItem]:
    """Всплески возвратов (П-26, D-55): все находки детектора, в том числе ниже порога ответа."""
    threshold = load_dictionaries().caveat_min_share if min_share is None else min_share
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT warehouse, value, period, rows, amount, note, class FROM dq_findings "
            "WHERE class IN ('returns_spike', 'returns_spike_candidate')"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for sl, code, month, n, amount, note, cls in rows:
        share_s, norm_s, z_s = [*str(note).split("|"), "", "", ""][:3]
        share = float(share_s or 0)
        out.append(
            SpikeItem(
                str(sl),
                str(code),
                str(month),
                int(n),
                float(amount),
                share,
                float(norm_s or 0),
                float(z_s) if z_s else None,
                share >= threshold and cls == "returns_spike",
                cls == "returns_spike_candidate",
            )
        )
    return sorted(out, key=lambda x: -x.share)


def plural(n: int, one: str, few: str, many: str) -> str:
    """«1 строка», «2 строки», «5 строк»."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def details(db: Path, cls: str, limit: int = 3) -> list[str]:
    """Где именно: склад и даты (пропуски, масштаб, единицы, скидка, дубли) — из находок сборки."""
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        col = DATE_FIELD.get(cls, "period")  # где у находки дата: value или note (день или «первый..последний»)
        rows = conn.execute(
            f"SELECT warehouse, MIN(substr({col}, 1, 10)), MAX(substr({col}, -10)), SUM(rows) FROM dq_findings "
            "WHERE class = ? AND warehouse IS NOT NULL AND warehouse <> '' GROUP BY warehouse ORDER BY SUM(rows) DESC",
            (cls,),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for wh, first, last, _n in rows[:limit]:
        span = str(first) if first == last else f"{first} … {last}"
        if not first:
            continue
        out.append(f"склад {wh}: {span}")
    return out


DATE_FIELD = {
    "scale_fixed": "note",
    "scale_suspect": "note",
    "unit_converted": "note",
    "discount_fraction": "note",
    "duplicate_exact": "value",
    "data_gap": "value",
}
WITH_DETAILS = ("data_gap", "scale_fixed", "scale_suspect", "duplicate_exact", "unit_converted", "discount_fraction")
TOP_CANDIDATES = 10


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    print(
        f"Качество данных: {args.db}\n\nСводка находок сборки (все классы; строки — все строки выгрузки, в том числе "
        "не вошедшие в выручку, поэтому в ответе по выручке их может быть меньше):"
    )
    for cls, label, n, amount, share, n_found in summary(args.db):
        rub = f"{amount:,.0f}".replace(",", " ")
        if cls in NOT_REVENUE:  # сумма не выручка строк: снятое завышение, возвраты
            money = f", {NOT_REVENUE[cls]} {rub} ₽" if amount else ""
        else:
            money = f", {rub} ₽ ({share:.2f} % выручки)" if amount else ""
        what = plural(n, "строка", "строки", "строк") if n else plural(n_found, "находка", "находки", "находок")
        where = details(args.db, cls) if cls in WITH_DETAILS else []
        print(f"- {label}: {what}{money}" + (f" — {'; '.join(where)}" if where else ""))
    items = report(args.db)
    print("\nНезнакомые и висячие значения (с подсказкой сопоставления):")
    if not items:
        print("- нет")
    for it in items:
        what = f"{CLASSES[it.cls]} · {it.field}" + (f" = «{it.value}»" if it.value else "")
        money = f"{it.amount:,.0f} ₽ ({it.share_pct:.2f} % выручки)".replace(",", " ") if it.amount else "без выручки"
        rows_txt = plural(it.rows, "строка", "строки", "строк")
        print(f"- {what}: {rows_txt}, {money}" + (f" — {it.hint}" if it.hint else ""))
    found = spikes(args.db)
    if found:
        n_cand = sum(x.candidate for x in found)
        print(
            f"\nВсплески возвратов по коду причины ({sum(x.in_answer for x in found)} из {len(found)} — в ответах, "
            f"{n_cand} — кандидаты, проверить; кандидатов — {min(n_cand, TOP_CANDIDATES)} крупнейших):"
        )
    shown_cand = 0
    for sp in found:
        if sp.candidate:
            shown_cand += 1
            if shown_cand > TOP_CANDIDATES:
                continue
        z = "код раньше не встречался" if sp.z is None else f"z = {sp.z:g}"
        level = (
            "кандидат (чувствительная модель), проверить"
            if sp.candidate
            else ("в ответе" if sp.in_answer else "ниже порога ответа")
        )
        print(
            f"- {sp.slice} · {sp.code} · {sp.month}: {plural(sp.rows, 'возврат', 'возврата', 'возвратов')}, "
            + f"{sp.amount:,.0f} ₽".replace(",", " ")
            + f" — {sp.share * 100:.2f} % выручки среза (норма {sp.norm * 100:.2f} %, {z}); {level}"
        )
    if found and shown_cand > TOP_CANDIDATES:
        print(
            f"- … и ещё {shown_cand - TOP_CANDIDATES} кандидатов (все — в dq_findings, класс returns_spike_candidate)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
