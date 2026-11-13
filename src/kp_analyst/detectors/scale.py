"""Детектор масштаба цены (I-02, D-34).

Сбой выгрузки вида «цена и сумма в копейках» выглядит так: в какой-то день на каком-то складе все строки
дороже обычного ровно в 10^k раз. Детектор ничего не знает о том, где и когда это было. Эталон строки —
медианная цена того же товара в той же единице продажи по всей выгрузке (так сравнимы и «уп», и «г», и
товары без прайса). Ищутся дни склада, где отклонение от эталона — целая степень десяти (|k| ≥ MIN_POWER).

- Устойчиво (≥ STABLE_SHARE строк дня дают ту же степень, их ≥ MIN_LINES) → цена делится на 10^k;
  сумма делится, только если она тоже завышена (сумма / количество против того же эталона).
- Неустойчиво → ничего не правим, строки помечаются «подозрение»; агент обязан сказать об этом в ответе.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

MIN_POWER = 2  # ×100 и больше: ×10 бывает у честной цены (другая фасовка), ×100 — нет
TOLERANCE = 0.3  # допуск в log10: ±×2 вокруг степени десяти
STABLE_SHARE = 0.9
MIN_LINES = 3

FIXED_PREFIX = "исправлен масштаб"
SUSPECT_PREFIX = "подозрение на масштаб"


@dataclass(frozen=True)
class ScaleEvent:
    warehouse: str
    date: str
    power: int  # 2 → в выгрузке ×100
    lines: int  # сколько строк исправлено (или помечено)
    fixed: bool
    amount_before: float
    amount_after: float

    @property
    def label(self) -> str:
        return scale_label(self.power)


def scale_label(power: int) -> str:
    """Чем исправляли: ×1/100 — делили (в выгрузке было в 100 раз больше), ×100 — умножали."""
    factor = 10 ** abs(power)
    return f"×1/{factor}" if power > 0 else f"×{factor}"


def _log_ratio(value: Any, ref: float | None, qty: Any = None) -> float | None:
    """log10(значение / эталон); с qty — значение на единицу (сумма / количество)."""
    try:
        v = float(value)
        if qty is not None:
            v = v / float(qty)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if ref is None or ref <= 0 or v <= 0 or not math.isfinite(v):
        return None
    return math.log10(v / ref)


def _ref_key(line: dict[str, Any]) -> tuple[Any, str] | None:
    if line.get("product_id") is None:
        return None
    return (line["product_id"], str(line.get("unit") or "").strip())


def _reference_prices(lines: list[dict[str, Any]]) -> dict[tuple[Any, str], float]:
    prices: dict[tuple[Any, str], list[float]] = defaultdict(list)
    for line in lines:
        key = _ref_key(line)
        try:
            price = float(line.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if key and price > 0:
            prices[key].append(price)
    return {k: statistics.median(v) for k, v in prices.items()}


def detect_and_fix(lines: Iterable[dict[str, Any]]) -> list[ScaleEvent]:
    """Находит дни склада с масштабом цены ×10^k и правит устойчивые. Меняет строки на месте, пишет `scale_note`."""
    lines = list(lines)
    ref = _reference_prices(lines)

    by_day: dict[tuple[str, str], list[tuple[dict[str, Any], float]]] = defaultdict(list)
    by_wh: dict[str, list[float]] = defaultdict(list)
    for line in lines:
        key = _ref_key(line)
        if key is None or not line.get("order_date"):
            continue
        lr = _log_ratio(line.get("price"), ref.get(key))
        if lr is None:
            continue
        wh = str(line.get("warehouse"))
        by_day[(wh, str(line["order_date"]))].append((line, lr))
        by_wh[wh].append(lr)

    baseline = {wh: statistics.median(v) for wh, v in by_wh.items()}
    events: list[ScaleEvent] = []
    for (wh, date), items in sorted(by_day.items()):
        dev = statistics.median(lr for _, lr in items) - baseline[wh]
        power = round(dev)
        if abs(power) < MIN_POWER or abs(dev - power) > TOLERANCE:
            continue
        matching = [(line, lr) for line, lr in items if abs(lr - baseline[wh] - power) <= TOLERANCE]
        stable = len(matching) >= MIN_LINES and len(matching) / len(items) >= STABLE_SHARE
        factor = 10.0**power
        label = scale_label(power)
        before = after = 0.0
        for line, _lr in matching if stable else items:
            amount = float(line.get("amount") or 0.0)
            before += amount
            if stable:
                line["price"] = float(line["price"]) / factor
                # сумма тоже завышена, если сумма / количество отстоит от эталона на ту же степень
                key = _ref_key(line)
                la = _log_ratio(amount, ref.get(key) if key else None, qty=line.get("qty"))
                if la is not None and abs(la - baseline[wh] - power) <= TOLERANCE:
                    amount = amount / factor
                    line["amount"] = amount
                line["scale_note"] = f"{FIXED_PREFIX} {label}"
            else:
                line["scale_note"] = f"{SUSPECT_PREFIX} {label}"
            after += amount
        n = len(matching) if stable else len(items)
        events.append(ScaleEvent(wh, date, power, n, stable, round(before, 2), round(after, 2)))
    return events
