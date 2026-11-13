"""Нормализация плана продаж (I-06): CSV рядом с выгрузкой → строки плана в рублях с действующей версией.

- Какой CSV — план и какая колонка что значит: по началу заголовков из `config/dictionaries.toml [plan]` (D-11).
- Десятичная запятая, пробелы в числе, BOM; единица суммы — по слову в заголовке («тыс.» → ×1000).
- Месяц `ММ.ГГГГ`, `ГГГГ-ММ` или дата → `ГГГГ-ММ`; регион и категория — через словари синонимов.
- Несколько версий одной ячейки (месяц × регион × категория) — действует последняя по номеру версии
  (`v2` после `v1`, `10` после `9`); остальные остаются в таблице с `effective = 0`. Месяц с несколькими
  версиями — находка `plan_versions` (какие версии, суммы, какая действует).
"""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kp_analyst.etl.normalize import Dictionaries, PlanColumns

_MONTH_DOT = re.compile(r"^(?:\d{1,2}\.)?(\d{1,2})\.(\d{4})$")
_MONTH_ISO = re.compile(r"^(\d{4})-(\d{1,2})(?:-\d{1,2})?$")
_NUM_PARTS = re.compile(r"\d+|\D+")


@dataclass
class PlanRow:
    month: str
    region: str | None
    category: str | None
    amount: float  # рубли
    version: str
    comment: str
    file: str
    region_raw: str
    category_raw: str
    effective: int = 0


@dataclass
class PlanProblem:
    cls: str  # unknown_value | plan_unparsed
    field: str
    value: str
    rows: int
    file: str
    note: str = ""


def _month(raw: str) -> str | None:
    text = raw.strip()
    for pattern, order in ((_MONTH_DOT, (2, 1)), (_MONTH_ISO, (1, 2))):
        m = pattern.match(text)
        if m:
            year, month = int(m.group(order[0])), int(m.group(order[1]))
            return f"{year:04d}-{month:02d}" if 1 <= month <= 12 else None
    return None


def _number(raw: str) -> float | None:
    text = raw.replace(" ", "").replace(" ", "").replace(",", ".").strip()
    try:
        return float(text)
    except ValueError:
        return None


def version_key(version: str) -> tuple[Any, ...]:
    """Порядок версий: числа внутри названия — как числа (`v10` после `v9`)."""
    return tuple((0, int(p)) if p.isdigit() else (1, p.casefold()) for p in _NUM_PARTS.findall(version))


def _columns(header: list[str], cfg: PlanColumns) -> dict[str, int] | None:
    cols: dict[str, int] = {}
    for i, name in enumerate(header):
        low = name.strip().casefold()
        for role, prefix in cfg.roles.items():
            if role not in cols and low.startswith(prefix):
                cols[role] = i
    return cols if {"month", "amount"} <= cols.keys() else None


def _unit(header: str, cfg: PlanColumns) -> float:
    low = header.casefold()
    return next((mult for word, mult in cfg.units.items() if re.search(rf"\b{re.escape(word)}", low)), 1.0)


def read_plan(path: Path, dicts: Dictionaries) -> tuple[list[PlanRow], list[PlanProblem]] | None:
    """Один CSV: строки плана и проблемы разбора; None — файл не план (нет колонок месяца и суммы)."""
    if dicts.plan is None:
        return None
    with path.open(encoding="utf-8-sig", newline="") as f:
        text = f.read()
    first = text.splitlines()[0] if text else ""
    delim = ";" if first.count(";") >= first.count(",") else ","
    reader = list(csv.reader(text.splitlines(), delimiter=delim))
    if not reader:
        return None
    header = reader[0]
    cols = _columns(header, dicts.plan)
    if cols is None:
        return None
    mult = _unit(header[cols["amount"]], dicts.plan)
    rows: list[PlanRow] = []
    bad: dict[tuple[str, str], int] = defaultdict(int)
    unknown: dict[tuple[str, str], int] = defaultdict(int)

    def cell(r: list[str], role: str) -> str:
        i = cols.get(role)
        return r[i].strip() if i is not None and i < len(r) else ""

    for r in reader[1:]:
        if not any(c.strip() for c in r):
            continue
        month, amount = _month(cell(r, "month")), _number(cell(r, "amount"))
        if month is None:
            bad[("month", cell(r, "month"))] += 1
            continue
        if amount is None:
            bad[("amount", cell(r, "amount"))] += 1
            continue
        region_raw, category_raw = cell(r, "region"), cell(r, "category")
        region = dicts.region(region_raw) if region_raw else None
        category = dicts.category(category_raw) if category_raw else None
        if region_raw and region is None:
            unknown[("plan.region", region_raw)] += 1
        if category_raw and category is None:
            unknown[("plan.category", category_raw)] += 1
        rows.append(
            PlanRow(
                month,
                region,
                category,
                round(amount * mult, 2),
                cell(r, "version"),
                cell(r, "comment"),
                path.name,
                region_raw,
                category_raw,
            )
        )
    problems = [PlanProblem("plan_unparsed", f, v, n, path.name) for (f, v), n in bad.items()]
    problems += [PlanProblem("unknown_value", f, v, n, path.name) for (f, v), n in unknown.items()]
    mark_effective(rows)
    return rows, problems


def mark_effective(rows: list[PlanRow]) -> None:
    """Действующая версия ячейки месяц × регион × категория — последняя по номеру версии."""
    best: dict[tuple[str, str, str, str], PlanRow] = {}
    for r in rows:
        key = (r.month, r.region_raw if r.region is None else r.region, r.category_raw, r.file)
        if key not in best or version_key(r.version) > version_key(best[key].version):
            best[key] = r
    for r in rows:
        r.effective = 0
    for r in best.values():
        r.effective = 1


@dataclass
class VersionNote:
    month: str
    versions: list[tuple[str, float, str]]  # (версия, сумма плана месяца, комментарий)
    effective: str


def version_notes(rows: list[PlanRow]) -> list[VersionNote]:
    """Месяцы, где в плане больше одной версии: суммы каждой версии и какая действует."""
    by_month: dict[str, dict[str, list[PlanRow]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_month[r.month][r.version].append(r)
    notes = []
    for month in sorted(by_month):
        vers = by_month[month]
        if len(vers) < 2:
            continue
        ordered = sorted(vers, key=version_key)
        notes.append(
            VersionNote(
                month,
                [
                    (v, round(sum(x.amount for x in vers[v]), 2), next((x.comment for x in vers[v] if x.comment), ""))
                    for v in ordered
                ],
                ordered[-1],
            )
        )
    return notes


def find_plans(sources: list[Path], dicts: Dictionaries) -> tuple[list[PlanRow], list[PlanProblem]]:
    """Все файлы плана рядом с кусками выгрузки (каждая папка — один раз)."""
    rows: list[PlanRow] = []
    problems: list[PlanProblem] = []
    seen: set[Path] = set()
    for src in sources:
        for f in sorted(src.parent.glob("*.csv")):
            if f.resolve() in seen:
                continue
            seen.add(f.resolve())
            got = read_plan(f, dicts)
            if got:
                rows += got[0]
                problems += got[1]
    return rows, problems
