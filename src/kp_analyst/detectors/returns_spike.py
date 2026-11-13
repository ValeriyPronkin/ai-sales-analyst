"""Всплеск возвратов по коду причины (П-26, D-55). Только находки; строки и выручку не меняет.

Ряд: для каждого среза (вся компания и каждый регион) и кода причины — по месяцам доля возвратов с этим кодом
к выручке среза за месяц. Месяц — всплеск, если его доля выше нормы колебаний ряда:

- норма — по истории **до** месяца, по месяцам, где код был (не меньше `MIN_HISTORY`), в логарифмах доли:
  колебания возвратов мультипликативные («в разы»), в линейной шкале обычный разброс выглядел бы выбросом;
- устойчиво к выбросам: медиана и MAD; модифицированный z = 0,6745 · (ln x − медиана) / MAD, всплеск при
  z ≥ `Z_THRESHOLD` = 3,5 — стандартный порог выбросов Иглевича — Хоглина (Iglewicz & Hoaglin, 1993), не по выгрузке;
- MAD = 0 — масштаб по среднему абсолютному отклонению (та же нормировка); кода в истории среза не было вовсе —
  «новый код», всплеск; код был, но реже `MIN_HISTORY` месяцев — норму не оценить, находки нет.

Доля считается внутри своего среза: всплеск в маленьком регионе не тонет в возвратах всей компании. Существенность
(доля выручки среза) — в находке; что из этого попадает в ответ, решает порог ответа (П-9), а не детектор.
Ни кодов, ни регионов, ни месяцев в коде нет (D-11).
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

Z_THRESHOLD = 3.5
MIN_HISTORY = 6  # медиана и MAD по меньшему числу точек неустойчивы
MAD_K = 0.6745  # MAD → σ нормального распределения (модифицированный z)
MEANAD_K = 0.7979  # среднее абс. отклонение → σ (= 1 / 1,2533)
ALL = "вся компания"


@dataclass(frozen=True)
class Spike:
    slice: str  # ALL или регион
    code: str
    month: str
    amount: float
    count: int
    share: float  # доля к выручке среза за месяц
    norm: float  # медиана доли в истории
    z: float | None  # None — кода в истории не было


def _months(first: str, last: str) -> list[str]:
    out, y, m = [], int(first[:4]), int(first[5:7])
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _linear_z(x: float, hist: list[float]) -> float | None:
    """Модифицированный z в линейной шкале (вся история, нули включены); None — кода в истории не было."""
    med = statistics.median(hist)
    mad = statistics.median(abs(h - med) for h in hist)
    if mad > 0:
        return MAD_K * (x - med) / mad
    mean_ad = statistics.fmean(abs(h - med) for h in hist)
    return MEANAD_K * (x - med) / mean_ad if mean_ad > 0 else None


def find_spikes(
    returns: Iterable[dict[str, Any]], revenue: dict[tuple[str, str], float], model: str = "log"
) -> list[Spike]:
    """returns: {month, code, region, amount}; revenue: (срез, месяц) → выручка (срез ALL — вся компания).

    model: «log» — для ответа (меньше ложных); «linear» — чувствительная, для dq_report «кандидат, проверить» (D-62).
    """
    amount: dict[tuple[str, str, str], float] = defaultdict(float)
    count: dict[tuple[str, str, str], int] = defaultdict(int)
    for r in returns:
        if not r.get("month"):
            continue
        for sl in {ALL, r.get("region")} - {None}:
            key = (str(sl), str(r["code"]), str(r["month"]))
            amount[key] += float(r["amount"] or 0.0)
            count[key] += 1
    months_all = sorted({m for _s, m in revenue})
    if not months_all:
        return []
    months = _months(months_all[0], months_all[-1])
    series: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
    for (sl, code, month), a in amount.items():
        series[(sl, code)][month] = a
    out = []
    for (sl, code), by_month in sorted(series.items()):
        rates = [(m, by_month.get(m, 0.0) / revenue[(sl, m)]) for m in months if revenue.get((sl, m))]
        for i, (month, x) in enumerate(rates):
            if i < MIN_HISTORY or x <= 0:
                continue
            hist = [h for _m, h in rates[:i]]
            if model == "linear":
                z_lin = _linear_z(x, hist)
                if z_lin is not None and z_lin < Z_THRESHOLD:
                    continue
                out.append(
                    Spike(
                        sl,
                        code,
                        month,
                        round(by_month[month], 2),
                        count[(sl, code, month)],
                        x,
                        statistics.median(hist),
                        None if z_lin is None else round(z_lin, 1),
                    )
                )
                continue
            positive = [math.log(h) for h in hist if h > 0]
            if not positive:
                z: float | None = None  # кода в истории среза не было — «новый код»
            elif len(positive) < MIN_HISTORY:
                continue  # код редкий: норму по стольким точкам не оценить
            else:
                # шум возвратов мультипликативный (доля «в разы», а не «на столько-то»): норма — в логарифмах
                lx, med = math.log(x), statistics.median(positive)
                mad = statistics.median(abs(h - med) for h in positive)
                mean_ad = statistics.fmean(abs(h - med) for h in positive)
                scale = mad / MAD_K if mad > 0 else (mean_ad / MEANAD_K if mean_ad > 0 else 0.0)
                if scale == 0:
                    continue
                z = (lx - med) / scale
                if z < Z_THRESHOLD:
                    continue
            out.append(
                Spike(
                    sl,
                    code,
                    month,
                    round(by_month[month], 2),
                    count[(sl, code, month)],
                    x,
                    statistics.median(hist),
                    None if z is None else round(z, 1),
                )
            )
    return out
