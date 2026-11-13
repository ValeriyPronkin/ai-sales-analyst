"""Детекторы единиц и долей скидки (I-04). Строки не теряются, сумма `amount` не меняется — на выручку не влияют.

Единицы. Строка продана не в единице каталога, а цена к прайсу — целая степень десяти (|k| ≥ MIN_POWER): товар
по каталогу в одной единице, а строка — в тысячной её доле (цена за грамм при прайсе за килограмм). Количество и
цена переводятся в единицу каталога: `qty_norm = qty × 10^k`, `price_norm = price / 10^k`. Фасовка («уп» против
«шт», ×6…×24) — не степень десяти с |k| ≥ 2, её не трогаем. Ни единиц, ни складов в коде нет (D-11).

Скидка. Обычно `discount_pct` — проценты (5 = 5 %). День склада, где ненулевые скидки почти все меньше 1, при том
что по всей выгрузке медиана ненулевой скидки ≥ 1, — склад пишет скидку долей (0,05). Такие значения × 100.
Если вся выгрузка пишет долями — сравнивать не с чем, ничего не меняем.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

MIN_POWER = 2
TOLERANCE = 0.3  # допуск в log10, как у масштаба цены (D-34)
STABLE_SHARE = 0.9
MIN_LINES = 3


@dataclass(frozen=True)
class NormEvent:
    """Агрегат для находки: склад, месяц, что на что, строк, сумма, первый и последний день."""

    warehouse: str
    month: str
    label: str
    lines: int
    amount: float
    first: str
    last: str


def _events(groups: dict[tuple[str, str, str], list[dict[str, Any]]]) -> list[NormEvent]:
    out = []
    for (wh, month, label), recs in sorted(groups.items()):
        dates = sorted(str(r["order_date"]) for r in recs if r.get("order_date"))
        out.append(
            NormEvent(
                wh,
                month,
                label,
                len(recs),
                round(sum(float(r["amount"] or 0.0) for r in recs), 2),
                dates[0] if dates else "",
                dates[-1] if dates else "",
            )
        )
    return out


def normalize_units(lines: Iterable[dict[str, Any]], catalog: dict[int, tuple[Any, Any]]) -> list[NormEvent]:
    """Ставит `qty_norm`, `unit_norm`, `price_norm` каждой строке; возвращает события перевода единиц.

    catalog: product_id → (единица каталога, цена прайса).
    """
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in lines:
        r["qty_norm"], r["unit_norm"], r["price_norm"] = r["qty"], r["unit"], r["price"]
        cat = catalog.get(int(r["product_id"])) if r.get("product_id") is not None else None
        if not cat:
            continue
        cat_unit, base = cat
        price = r["price"]
        if not cat_unit or r["unit"] == cat_unit or not base or not price or price <= 0 or base <= 0:
            continue
        log = math.log10(float(price) / float(base))
        k = round(log)
        if abs(k) < MIN_POWER or abs(log - k) > TOLERANCE:
            continue
        factor = 10.0**k
        r["qty_norm"] = float(r["qty"]) * factor if r["qty"] is not None else None
        r["price_norm"] = float(price) / factor
        r["unit_norm"] = cat_unit
        groups[(str(r["warehouse"]), str(r.get("month") or ""), f"{r['unit']}→{cat_unit} ×{factor:g}")].append(r)
    return _events(groups)


def normalize_discounts(lines: Iterable[dict[str, Any]]) -> list[NormEvent]:
    """Ставит `discount_norm` каждой строке (проценты); возвращает события «скидка долей → × 100»."""
    recs = list(lines)
    nonzero = [float(r["discount_pct"]) for r in recs if r.get("discount_pct")]
    for r in recs:
        r["discount_norm"] = r.get("discount_pct")
    if not nonzero or statistics.median(nonzero) < 1:
        return []
    by_day: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in recs:
        if r.get("discount_pct"):
            by_day[(str(r["warehouse"]), str(r.get("order_date") or ""))].append(r)
    # Решение по дню склада: True — доли, False — проценты, None — строк мало (решают соседние дни)
    verdict: dict[tuple[str, str], bool | None] = {}
    for key, day_recs in by_day.items():
        n_small = sum(1 for r in day_recs if 0 < float(r["discount_pct"]) < 1)
        verdict[key] = None if len(day_recs) < MIN_LINES else n_small / len(day_recs) >= STABLE_SHARE
    days_by_wh: dict[str, list[str]] = defaultdict(list)
    for wh, day in sorted(verdict):
        days_by_wh[wh].append(day)
    for wh, days in days_by_wh.items():
        for i, day in enumerate(days):
            if verdict[(wh, day)] is not None:
                continue
            before = next((verdict[(wh, d)] for d in reversed(days[:i]) if verdict[(wh, d)] is not None), None)
            after = next((verdict[(wh, d)] for d in days[i + 1 :] if verdict[(wh, d)] is not None), None)
            # мало строк: как соседи, если они согласны; на краю данных — как единственный сосед;
            # соседи расходятся (день переключения формата) — по своим строкам: все ли скидки дня < 1
            day_recs = by_day[(wh, day)]
            own = sum(1 for r in day_recs if 0 < float(r["discount_pct"]) < 1) / len(day_recs) >= STABLE_SHARE
            if before is None or after is None:
                verdict[(wh, day)] = bool(before if after is None else after)
            elif before != after:
                verdict[(wh, day)] = own
            else:
                verdict[(wh, day)] = before

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for (wh, day), day_recs in by_day.items():
        if not verdict[(wh, day)]:
            continue
        small = [r for r in day_recs if 0 < float(r["discount_pct"]) < 1]
        for r in small:
            r["discount_norm"] = round(float(r["discount_pct"]) * 100, 6)
            groups[(wh, str(r.get("month") or ""), "доля → %")].append(r)
    return _events(groups)
