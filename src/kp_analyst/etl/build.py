"""Сборка clean.db из одного или нескольких кусков выгрузки (D-21).

Источник открывается только на чтение (`mode=ro`, `query_only`). clean.db — производная: пишет только ETL,
собирается заново целиком и подменяется атомарно.

Правила (S2):
- даты приводятся к ISO; строки не в ISO — находка `date_format`, нераспознанные — `date_unparsed`;
- дубли по ключу `(order_id, line_no)` (I-01): полные — `duplicate_exact`, одна строка остаётся;
  разные строки с одним ключом — `duplicate_conflict`, остаётся строка из более позднего куска (стык кусков, D-21);
  находка — по дню (value — дата `ГГГГ-ММ-ДД`), складу и куску: где и когда, сколько строк и на какую сумму;
- выручка по D-20: классы статусов из конфига, неизвестный статус — находка и не выручка;
- регион продажи = регион клиента в CRM после словаря (D-9); клиента нет в CRM — `client_not_in_crm`,
  значение не из словаря — `unknown_value`; в обоих случаях регион продажи пустой («не определён»).
- масштаб цены (I-02, D-34): дни склада с ценой ×10^k к прайсу — устойчивые исправляются (`scale_fixed`),
  неустойчивые помечаются (`scale_suspect`); у строки — `scale_note`.
- пропуски (I-03, D-35): рабочие дни склада без строк — `data_gap` на каждый задетый месяц; value — весь
  пропуск `ГГГГ-ММ-ДД..ГГГГ-ММ-ДД`, note — пропущенных рабочих дней в этом месяце; строк и суммы нет.
- единицы и доли скидки (I-04): строка не в единице каталога с ценой ×10^k к прайсу — `qty_norm`, `price_norm`,
  `unit_norm` в единице каталога (`unit_converted`); скидка долей на складе в день — `discount_norm` в процентах
  (`discount_fraction`). `amount` не меняется; note находки — первый и последний день `ГГГГ-ММ-ДД..ГГГГ-ММ-ДД`.
- незнакомые и висячие значения (I-05, D-7): у `unknown_value` в note — подсказка «похоже на: …»; код менеджера
  вне справочника — `unknown_code` (в продажах — строки выручки, в CRM — клиенты), пустой код — `empty_code`.
  Только находки, строки не меняются. Отчёт с долей выручки — `python -m kp_analyst.etl.dq_report`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.config import REPO_ROOT
from kp_analyst.detectors.dangling import code_hint, code_regions, suggest
from kp_analyst.detectors.gaps import find_gaps
from kp_analyst.detectors.open_period import find_open_tail
from kp_analyst.detectors.returns_spike import ALL as ALL_SLICE
from kp_analyst.detectors.returns_spike import find_spikes
from kp_analyst.detectors.scale import detect_and_fix
from kp_analyst.detectors.units import normalize_discounts, normalize_units
from kp_analyst.etl.catalog import describe_sources
from kp_analyst.etl.normalize import Dictionaries, load_dictionaries, parse_date
from kp_analyst.etl.plan import find_plans, version_notes

DEFAULT_SOURCE = REPO_ROOT / "task" / "data" / "sales.db"
DEFAULT_OUT = REPO_ROOT / "build" / "clean.db"
UNKNOWN_REGION = "не определён"

SALES_COLS = (
    "order_id",
    "line_no",
    "order_date",
    "client_id",
    "product_id",
    "qty",
    "unit",
    "price",
    "amount",
    "discount_pct",
    "warehouse",
    "status",
    "manager_code",
)

SCHEMA = f"""
CREATE TABLE sales (
    order_id TEXT, line_no INTEGER, order_date TEXT, month TEXT, client_id INTEGER, product_id INTEGER,
    qty REAL, unit TEXT, price REAL, amount REAL, discount_pct REAL, warehouse TEXT, status INTEGER,
    status_class TEXT, in_revenue INTEGER, manager_code TEXT, region TEXT, source TEXT, scale_note TEXT,
    dup_dropped INTEGER, dup_amount REAL, dup_conflict INTEGER, date_dmy INTEGER,
    qty_norm REAL, unit_norm TEXT, price_norm REAL, discount_norm REAL, category TEXT, channel TEXT
);
CREATE TABLE clients (
    client_id INTEGER PRIMARY KEY, client_name TEXT, channel_raw TEXT, region_raw TEXT, region TEXT,
    manager_code TEXT, segment TEXT, created_at TEXT, is_active_raw TEXT, source TEXT,
    channel TEXT, is_active INTEGER, is_test INTEGER, inn_key TEXT
);
CREATE TABLE managers (
    manager_code TEXT PRIMARY KEY, fio TEXT, region_raw TEXT, region TEXT, hire_date TEXT, fire_date TEXT,
    source TEXT
);
CREATE TABLE products (
    product_id INTEGER PRIMARY KEY, article TEXT, name TEXT, category TEXT, brand TEXT, unit TEXT,
    weight REAL, pack_qty INTEGER, base_price REAL, is_active INTEGER, source TEXT, category_raw TEXT
);
CREATE TABLE returns (
    return_id TEXT PRIMARY KEY, return_date TEXT, month TEXT, order_id TEXT, product_id INTEGER, qty REAL,
    amount REAL, reason_code TEXT, comment TEXT, source TEXT,
    region TEXT, client_id INTEGER, manager_code TEXT, warehouse TEXT, channel TEXT, category TEXT, matched TEXT
);
CREATE TABLE dq_findings (
    class TEXT, field TEXT, value TEXT, period TEXT, warehouse TEXT, source TEXT,
    rows INTEGER, amount REAL, note TEXT
);
CREATE TABLE plan (
    month TEXT, region TEXT, category TEXT, amount REAL, version TEXT, comment TEXT, effective INTEGER,
    file TEXT, region_raw TEXT, category_raw TEXT
);
CREATE TABLE build_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX sales_month_region ON sales(month, region);
CREATE INDEX sales_order ON sales(order_id);
CREATE INDEX returns_month ON returns(month);
CREATE VIEW v_revenue_lines AS SELECT * FROM sales WHERE in_revenue = 1;
CREATE VIEW v_revenue_month_region AS
    SELECT month, COALESCE(region, '{UNKNOWN_REGION}') AS region,
           SUM(amount) AS revenue, COUNT(*) AS lines
    FROM sales WHERE in_revenue = 1 GROUP BY month, COALESCE(region, '{UNKNOWN_REGION}');
"""


def open_source_ro(path: Path) -> sqlite3.Connection:
    """Источник заказчика — только чтение. Запись падает и на уровне файла, и на уровне соединения."""
    if not path.exists():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    conn.row_factory = sqlite3.Row
    return conn


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _rows(conn: sqlite3.Connection, table: str) -> Iterator[sqlite3.Row]:
    if table in _tables(conn):
        yield from conn.execute(f"SELECT rowid AS _rowid, * FROM {table} ORDER BY rowid")


@dataclass
class Findings:
    """Агрегированные находки: ключ → [строк, сумма]. Строки данных сюда не попадают."""

    data: dict[tuple[str, str, str, str, str, str, str], list[float]] = field(
        default_factory=lambda: defaultdict(lambda: [0, 0.0])
    )

    def add(
        self,
        cls: str,
        *,
        field_name: str = "",
        value: Any = "",
        period: str | None = "",
        warehouse: Any = "",
        source: str = "",
        amount: Any = 0.0,
        note: str = "",
    ) -> None:
        key = (
            cls,
            field_name,
            "" if value is None else str(value),
            period or "",
            "" if warehouse is None else str(warehouse),
            source,
            note,
        )
        bucket = self.data[key]
        bucket[0] += 1
        bucket[1] += float(amount or 0.0)

    def add_many(self, cls: str, lines: int, amount: float, **kw: Any) -> None:
        self.add(cls, amount=amount, **kw)
        self.data[self._key(cls, **kw)][0] += lines - 1

    @staticmethod
    def _key(
        cls: str,
        *,
        field_name: str = "",
        value: Any = "",
        period: str | None = "",
        warehouse: Any = "",
        source: str = "",
        note: str = "",
    ) -> tuple[str, str, str, str, str, str, str]:
        return (
            cls,
            field_name,
            "" if value is None else str(value),
            period or "",
            "" if warehouse is None else str(warehouse),
            source,
            note,
        )

    def rows(self) -> list[tuple[Any, ...]]:
        out = []
        for (cls, fld, val, period, wh, src, note), (n, amt) in sorted(self.data.items()):
            out.append((cls, fld, val, period or None, wh or None, src or None, int(n), round(amt, 2), note or None))
        return out


@dataclass
class BuildReport:
    out: Path
    sources: list[dict[str, Any]]
    lines_in: int
    lines_out: int
    findings: dict[str, int]
    revenue_total: float
    gaps: list[tuple[str, str, int]] = field(default_factory=list)  # склад, «от..до», рабочих дней


def _months(date_from: str, date_to: str) -> list[str]:
    """'2025-07-28', '2025-08-02' → ['2025-07', '2025-08']."""
    y, m = int(date_from[:4]), int(date_from[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= date_to[:7]:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _sales_payload(row: sqlite3.Row, date_iso: str | None) -> tuple[Any, ...]:
    """То, что сравнивается при поиске дублей: все поля строки, дата — уже в ISO."""
    return tuple(date_iso if c == "order_date" else row[c] for c in SALES_COLS)


def _vocab_findings(findings: Findings, dicts: Dictionaries, products: Any, clients: Any) -> None:
    """Категория, канал, признак активности не из словаря — находка `unknown_value` с подсказкой (I-05, I-09)."""
    checks = (
        ("products.category", products, "category", dicts.category, dicts.categories),
        ("clients.channel", clients, "channel", dicts.channel, dicts.channels),
        ("clients.is_active", clients, "is_active", dicts.flag, None),
    )
    for field_name, items, key, lookup, table in checks:
        if table is not None and not table:
            continue  # словаря нет — незнакомое не определить
        if table is None and not dicts.flags:
            continue
        unknown: Counter[str] = Counter()
        for item in items:
            raw = item.get(key)
            if raw is not None and str(raw).strip() and lookup(raw) is None:
                unknown[str(raw)] += 1
        for raw, n in sorted(unknown.items()):
            hint = suggest(raw, table) if table else None
            findings.add_many(
                "unknown_value",
                n,
                0.0,
                field_name=field_name,
                value=raw,
                note=f"похоже на: {hint}" if hint else "похожего в словаре нет",
            )


def _return_slice(
    r: dict[str, Any],
    by_line: dict[tuple[str, Any], tuple[Any, ...]],
    by_order: dict[str, tuple[Any, ...]],
    products: dict[int, dict[str, Any]],
) -> tuple[Any, ...]:
    """Регион, клиент, менеджер, склад, канал — по строке того же товара в заказе (иначе по заказу); категория —
    по товару возврата; matched — line / order / пусто (заказа нет в выгрузке)."""
    key = (str(r.get("order_id")), r.get("product_id"))
    matched: str | None = "line" if key in by_line else ("order" if key[0] in by_order else None)
    attrs = by_line.get(key) or by_order.get(key[0]) or (None, None, None, None, None)
    pid = r.get("product_id")
    category = (products.get(int(pid)) or {}).get("category_norm") if pid is not None else None
    return (*attrs, category, matched)


def build(sources: list[Path], out: Path, dicts: Dictionaries | None = None) -> BuildReport:
    if not sources:
        raise ValueError("нужен хотя бы один источник")
    dicts = dicts or load_dictionaries()
    findings = Findings()
    meta_sources: list[dict[str, Any]] = []

    clients: dict[int, dict[str, Any]] = {}
    managers: dict[str, dict[str, Any]] = {}
    products: dict[int, dict[str, Any]] = {}
    returns: dict[str, dict[str, Any]] = {}
    sales: dict[tuple[str, int], tuple[tuple[Any, ...], dict[str, Any]]] = {}
    lines_in = 0

    for idx, path in enumerate(sources):
        name = f"{idx}:{path.name}"
        conn = open_source_ro(path)
        try:
            if "sales_lines" not in _tables(conn):
                raise ValueError(f"{path}: нет таблицы sales_lines")
            n_src = 0
            for r in _rows(conn, "clients"):
                clients[int(r["client_id"])] = {**dict(r), "source": name}
            for r in _rows(conn, "managers"):
                managers[str(r["manager_code"])] = {**dict(r), "source": name}
            for r in _rows(conn, "products"):
                products[int(r["product_id"])] = {**dict(r), "source": name}
            for r in _rows(conn, "returns"):
                iso, _fmt = parse_date(r["return_date"])
                returns[str(r["return_id"])] = {**dict(r), "return_date": iso, "source": name}
            for r in _rows(conn, "sales_lines"):
                n_src += 1
                iso, fmt = parse_date(r["order_date"])
                month = iso[:7] if iso else None
                if fmt == "dmy":
                    findings.add(
                        "date_format",
                        field_name="order_date",
                        value="ДД.ММ.ГГГГ",
                        period=month,
                        warehouse=r["warehouse"],
                        source=name,
                        amount=r["amount"],
                    )
                elif fmt in ("unparsed", "empty"):
                    findings.add(
                        "date_unparsed",
                        field_name="order_date",
                        value=r["order_date"],
                        warehouse=r["warehouse"],
                        source=name,
                        amount=r["amount"],
                    )
                key = (str(r["order_id"]), int(r["line_no"]))
                payload = _sales_payload(r, iso)
                record = {
                    **{c: r[c] for c in SALES_COLS},
                    "order_date": iso,
                    "month": month,
                    "source": name,
                    # пометки качества у оставленной строки — чтобы оговорки считались по срезу (D-39)
                    "dup_dropped": 0,
                    "dup_amount": 0.0,
                    "dup_conflict": 0,
                    "date_dmy": int(fmt == "dmy"),
                }
                if key in sales:
                    prev_payload, prev = sales[key]
                    if prev_payload == payload:
                        prev["dup_dropped"] += 1
                        prev["dup_amount"] += float(r["amount"] or 0.0)
                        findings.add(
                            "duplicate_exact",
                            field_name="order_id,line_no",
                            value=iso or "",
                            period=month,
                            warehouse=r["warehouse"],
                            source=name,
                            amount=r["amount"],
                        )
                        continue
                    findings.add(
                        "duplicate_conflict",
                        field_name="order_id,line_no",
                        value=iso or "",
                        period=month,
                        warehouse=r["warehouse"],
                        source=name,
                        amount=r["amount"],
                        note="оставлена строка из более позднего куска"
                        if prev["source"] != name
                        else "оставлена первая строка",
                    )
                    if prev["source"] == name:
                        prev["dup_conflict"] += 1
                        continue
                    record["dup_conflict"] = prev["dup_conflict"] + 1
                sales[key] = (payload, record)
            lines_in += n_src
            meta_sources.append({"name": name, "file": path.name, "sha256": _sha256(path), "sales_lines": n_src})
        finally:
            conn.close()

    # Регион клиента по словарю (D-7, D-9)
    for c in clients.values():
        c["region_norm"] = dicts.region(c.get("region"))
    for m in managers.values():
        m["region_norm"] = dicts.region(m.get("region"))
    # Категория, канал, признак активности (I-09): через словари; незнакомое — находка с подсказкой (D-7)
    for p in products.values():
        p["category_norm"] = dicts.category(p.get("category"))
    for c in clients.values():
        c["channel_norm"] = dicts.channel(c.get("channel"))
        c["active_norm"] = dicts.flag(c.get("is_active"))
        inn = re.sub(r"\D", "", str(c.get("inn") or ""))
        # ИНН в clean.db не копируется (ПДн); ключ нужен только чтобы считать карточки-дубли одного покупателя
        c["inn_key"] = hashlib.sha256(inn.encode()).hexdigest()[:16] if inn else None
    _vocab_findings(findings, dicts, products.values(), clients.values())
    # Тестовый клиент: есть заказы, и все они в тестовом статусе (D-20) — в счёт клиентов не входит
    statuses: dict[int, set[str]] = defaultdict(set)
    for _p, rec in sales.values():
        if rec["client_id"] is not None:
            statuses[int(rec["client_id"])].add(dicts.status.classify(rec["status"])[0])
    for cid, c in clients.items():
        c["is_test"] = int(statuses.get(cid) == {"test"})

    # Масштаб цены (I-02): до выручки, чтобы итоги считались по исправленным суммам
    for ev in detect_and_fix(rec for _p, rec in sales.values()):
        findings.add_many(
            "scale_fixed" if ev.fixed else "scale_suspect",
            ev.lines,
            ev.amount_before - ev.amount_after if ev.fixed else ev.amount_before,
            field_name="price,amount" if ev.fixed else "price",
            value=ev.label,
            period=ev.date[:7],
            warehouse=ev.warehouse,
            note=ev.date,
        )

    # Единицы и доли скидки (I-04): нормализованные колонки рядом с исходными, сумма не меняется
    catalog = {pid: (p.get("unit"), p.get("base_price")) for pid, p in products.items()}
    for cls, field_name, events in (
        ("unit_converted", "unit,qty,price", normalize_units((rec for _p, rec in sales.values()), catalog)),
        ("discount_fraction", "discount_pct", normalize_discounts(rec for _p, rec in sales.values())),
    ):
        for ne in events:
            findings.add_many(
                cls,
                ne.lines,
                ne.amount,
                field_name=field_name,
                value=ne.label,
                period=ne.month,
                warehouse=ne.warehouse,
                note=f"{ne.first}..{ne.last}",
            )

    # Пропуски в данных (I-03): только находка, строки не меняются
    gaps = find_gaps(rec for _p, rec in sales.values())
    for gap in gaps:
        for month in _months(gap.date_from, gap.date_to):
            findings.add_many(
                "data_gap",
                0,
                0.0,
                value=f"{gap.date_from}..{gap.date_to}",
                period=month,
                warehouse=gap.warehouse,
                note=str(sum(1 for d in gap.dates if d.startswith(month))),
            )

    # Висячие коды менеджеров (I-05): только если справочник менеджеров есть в выгрузке
    known_codes = set(managers)
    regions_by_code = code_regions(clients.values())
    hints: dict[str, str | None] = {}
    if known_codes:
        crm_unknown = Counter(
            str(c["manager_code"])
            for c in clients.values()
            if c.get("manager_code") is not None
            and str(c["manager_code"]).strip()
            and str(c["manager_code"]) not in known_codes
        )
        for code, n in sorted(crm_unknown.items()):
            findings.add_many(
                "unknown_code",
                n,
                0.0,
                field_name="clients.manager_code",
                value=code,
                note=code_hint(code, regions_by_code),
            )

    sales_rows = []
    revenue_total = 0.0
    for _payload, s in sales.values():
        status_class, in_revenue = dicts.status.classify(s["status"])
        if status_class == "unknown":
            findings.add(
                "unknown_status",
                field_name="status",
                value=s["status"],
                period=s["month"],
                warehouse=s["warehouse"],
                source=s["source"],
                amount=s["amount"],
            )
        client = clients.get(int(s["client_id"])) if s["client_id"] is not None else None
        region = client["region_norm"] if client else None
        product = (products.get(int(s["product_id"])) if s["product_id"] is not None else None) or {}
        if in_revenue:
            if client is None:
                findings.add(
                    "client_not_in_crm",
                    field_name="client_id",
                    period=s["month"],
                    warehouse=s["warehouse"],
                    source=s["source"],
                    amount=s["amount"],
                )
            elif region is None:
                raw = str(client.get("region") or "")
                if raw not in hints:
                    hints[raw] = suggest(raw, dicts.regions)
                findings.add(
                    "unknown_value",
                    field_name="clients.region",
                    value=client.get("region"),
                    period=s["month"],
                    warehouse=s["warehouse"],
                    source=s["source"],
                    amount=s["amount"],
                    note="регион продажи не определён"
                    + (f"; похоже на: {hints[raw]}" if hints[raw] else "; похожего в словаре нет"),
                )
            code = s["manager_code"]
            if code is None or not str(code).strip():
                findings.add(
                    "empty_code",
                    field_name="manager_code",
                    period=s["month"],
                    warehouse=s["warehouse"],
                    source=s["source"],
                    amount=s["amount"],
                )
            elif known_codes and str(code) not in known_codes:
                findings.add(
                    "unknown_code",
                    field_name="manager_code",
                    value=code,
                    period=s["month"],
                    warehouse=s["warehouse"],
                    source=s["source"],
                    amount=s["amount"],
                    note=code_hint(str(code), regions_by_code),
                )
            revenue_total += float(s["amount"] or 0.0)
        sales_rows.append(
            (
                s["order_id"],
                s["line_no"],
                s["order_date"],
                s["month"],
                s["client_id"],
                s["product_id"],
                s["qty"],
                s["unit"],
                s["price"],
                s["amount"],
                s["discount_pct"],
                s["warehouse"],
                s["status"],
                status_class,
                int(in_revenue),
                s["manager_code"],
                region,
                s["source"],
                s.get("scale_note"),
                s.get("dup_dropped", 0),
                s.get("dup_amount", 0.0),
                s.get("dup_conflict", 0),
                s.get("date_dmy", 0),
                s.get("qty_norm", s["qty"]),
                s.get("unit_norm", s["unit"]),
                s.get("price_norm", s["price"]),
                s.get("discount_norm", s["discount_pct"]),
                product.get("category_norm"),
                client.get("channel_norm") if client else None,
            )
        )

    # Срез возврата (07, п.6; D-61): строка продажи того же товара в том же заказе; нет такой — первая строка
    # заказа. Один возврат — один срез: сумма возвратов по группам любого измерения = итог.
    by_line: dict[tuple[str, Any], tuple[Any, ...]] = {}
    by_order: dict[str, tuple[Any, ...]] = {}
    for row in sorted(sales_rows, key=lambda x: (str(x[0]), x[1] or 0)):
        attrs = (row[16], row[4], row[15], row[11], row[28])
        by_line.setdefault((str(row[0]), row[5]), attrs)
        by_order.setdefault(str(row[0]), attrs)

    # Всплеск возвратов по коду причины (П-26, D-55): только находки; регион — срез возврата (D-61)
    rev: dict[tuple[str, str], float] = defaultdict(float)
    for row in sales_rows:
        if row[14] and row[3]:
            rev[(ALL_SLICE, str(row[3]))] += float(row[9] or 0.0)
            if row[16]:
                rev[(str(row[16]), str(row[3]))] += float(row[9] or 0.0)
    spike_input = [
        {
            "month": (r["return_date"] or "")[:7] or None,
            "code": str(r.get("reason_code") or "").strip() or "пусто",
            "region": _return_slice(r, by_line, by_order, products)[0],
            "amount": r.get("amount"),
        }
        for r in returns.values()
    ]
    # два уровня (решение человека, D-62): в ответ — логарифмическая модель; линейная (чувствительная) — только
    # в dq_report «кандидат, проверить», если логарифмическая этот месяц не отметила
    answer_level = find_spikes(spike_input, dict(rev))
    seen = {(sp.slice, sp.code, sp.month) for sp in answer_level}
    candidates = [
        sp for sp in find_spikes(spike_input, dict(rev), "linear") if (sp.slice, sp.code, sp.month) not in seen
    ]
    for cls, spikes_found in (("returns_spike", answer_level), ("returns_spike_candidate", candidates)):
        for sp in spikes_found:
            findings.add_many(
                cls,
                sp.count,
                sp.amount,
                field_name="returns.reason_code",
                value=sp.code,
                period=sp.month,
                warehouse=sp.slice,
                note=f"{sp.share:.6f}|{sp.norm:.6f}|{'' if sp.z is None else sp.z}",
            )

    # План (I-06): файлы плана рядом с выгрузкой; сумма в рублях, действующая версия ячейки — последняя
    plan_rows, plan_problems = find_plans(sources, dicts)
    for pp in plan_problems:
        findings.add_many(pp.cls, pp.rows, 0.0, field_name=pp.field, value=pp.value, note=pp.file)
    for vn in version_notes(plan_rows):
        findings.add_many(
            "plan_versions",
            sum(1 for r in plan_rows if r.month == vn.month),
            0.0,
            field_name="plan.version",
            value=", ".join(v for v, _a, _c in vn.versions),
            period=vn.month,
            note="; ".join(f"{v}: {a:.2f} ₽" + (f" ({c})" if c else "") for v, a, c in vn.versions)
            + f"; действует {vn.effective}",
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    try:
        db.executescript(SCHEMA)
        db.executemany(f"INSERT INTO sales VALUES ({','.join('?' * 29)})", sales_rows)
        db.executemany(
            "INSERT INTO clients VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    c["client_id"],
                    c.get("client_name"),
                    c.get("channel"),
                    c.get("region"),
                    c["region_norm"],
                    c.get("manager_code"),
                    c.get("segment"),
                    c.get("created_at"),
                    c.get("is_active"),
                    c["source"],
                    c["channel_norm"],
                    None if c["active_norm"] is None else int(c["active_norm"]),
                    c["is_test"],
                    c["inn_key"],
                )
                for c in clients.values()
            ],
        )
        db.executemany(
            "INSERT INTO managers VALUES (?,?,?,?,?,?,?)",
            [
                (
                    m["manager_code"],
                    m.get("fio"),
                    m.get("region"),
                    m["region_norm"],
                    m.get("hire_date"),
                    m.get("fire_date"),
                    m["source"],
                )
                for m in managers.values()
            ],
        )
        db.executemany(
            "INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    p["product_id"],
                    p.get("article"),
                    p.get("name"),
                    p["category_norm"],
                    p.get("brand"),
                    p.get("unit"),
                    p.get("weight"),
                    p.get("pack_qty"),
                    p.get("base_price"),
                    p.get("is_active"),
                    p["source"],
                    p.get("category"),
                )
                for p in products.values()
            ],
        )
        db.executemany(
            "INSERT INTO returns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    r["return_id"],
                    r["return_date"],
                    r["return_date"][:7] if r["return_date"] else None,
                    r.get("order_id"),
                    r.get("product_id"),
                    r.get("qty"),
                    r.get("amount"),
                    r.get("reason_code"),
                    r.get("comment"),
                    r["source"],
                    *_return_slice(r, by_line, by_order, products),
                )
                for r in returns.values()
            ],
        )
        # Незакрытый период (задание 13): по уже записанным продажам и возвратам — только находка
        tail = find_open_tail(
            db.execute(
                "SELECT order_date, CAST(status AS TEXT), COUNT(*) FROM sales WHERE in_revenue = 1 "
                "AND status IS NOT NULL AND order_date IS NOT NULL GROUP BY 1, 2"
            ).fetchall(),
            dict(
                db.execute(
                    "SELECT CAST(s.status AS TEXT), COUNT(*) FROM returns r JOIN (SELECT DISTINCT order_id, status "
                    "FROM sales) s ON s.order_id = r.order_id GROUP BY 1"
                ).fetchall()
            ),
        )
        if tail:
            amount = db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM sales WHERE in_revenue = 1 AND CAST(status AS TEXT) = ? "
                "AND order_date BETWEEN ? AND ?",
                (tail.status, tail.date_from, tail.date_to),
            ).fetchone()[0]
            for month in _months(tail.date_from, tail.date_to):
                findings.add_many(
                    "open_period",
                    tail.lines,
                    float(amount),
                    field_name="status",
                    value=tail.status,
                    period=month,
                    note=f"{tail.date_from}..{tail.date_to}|{tail.share_tail}|{tail.share_usual}",
                )
        db.executemany("INSERT INTO dq_findings VALUES (?,?,?,?,?,?,?,?,?)", findings.rows())
        db.executemany(
            "INSERT INTO plan VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    r.month,
                    r.region,
                    r.category,
                    r.amount,
                    r.version,
                    r.comment,
                    r.effective,
                    r.file,
                    r.region_raw,
                    r.category_raw,
                )
                for r in plan_rows
            ],
        )
        meta = {
            "built_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "sources": json.dumps(meta_sources, ensure_ascii=False),
            "unknown_region_label": UNKNOWN_REGION,
            # Что есть в выгрузке — схема и описания полей, без строк (D-46)
            "catalog": json.dumps(describe_sources(sources), ensure_ascii=False),
        }
        db.executemany("INSERT INTO build_meta VALUES (?, ?)", meta.items())
        db.commit()
    finally:
        db.close()
    os.replace(tmp, out)

    per_class: dict[str, int] = defaultdict(int)
    for row in findings.rows():
        per_class[row[0]] += row[6]
    return BuildReport(
        out,
        meta_sources,
        lines_in,
        len(sales_rows),
        dict(per_class),
        round(revenue_total, 2),
        [(g.warehouse, f"{g.date_from}..{g.date_to}", g.days) for g in gaps],
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Собрать clean.db из выгрузки (только чтение источника)")
    parser.add_argument(
        "--source",
        action="append",
        type=Path,
        help="кусок выгрузки (sqlite); можно несколько, порядок = от старых к новым",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    env_sources = [Path(p) for p in os.environ.get("KP_SOURCES", "").split(os.pathsep) if p]
    sources = args.source or env_sources or [DEFAULT_SOURCE]
    report = build(sources, args.out)
    print(f"clean.db: {report.out}")
    for s in report.sources:
        print(f"  источник {s['name']}: {s['sales_lines']} строк продаж, sha256 {s['sha256'][:12]}…")
    print(f"  строк продаж: на входе {report.lines_in}, в clean.db {report.lines_out}")
    total = f"{report.revenue_total:,.2f}".replace(",", " ")
    print(f"  выручка (D-20), всего: {total} ₽")
    for cls, n in sorted(report.findings.items()):
        if cls != "data_gap":
            print(f"  находка {cls}: {n} строк")
    for wh, span, days in report.gaps:
        print(f"  находка data_gap: склад {wh}, {span}, рабочих дней без строк — {days}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
