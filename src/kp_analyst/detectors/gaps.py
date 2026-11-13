"""Детектор пропусков в данных (I-03, D-35).

Сбой выгрузки вида «склад несколько дней ничего не выгрузил» выглядит так: в рабочие для склада дни нет ни
одной строки. Детектор ничего не знает о том, где и когда это было, и ничего не исправляет — только находит.

- Рабочие дни недели склада — те, в которые он продавал хотя бы в WORKDAY_SHARE недель периода выгрузки
  (так воскресенье-выходной не считается пропуском).
- Пропуск — подряд не меньше MIN_DAYS рабочих дней склада без строк.
- День, пустой на всех складах сразу, — общий выходной (праздник), а не сбой одного склада: не пропуск.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

WORKDAY_SHARE = 0.5
MIN_DAYS = 2

PREFIX = "Пропуск в данных"


@dataclass(frozen=True)
class GapEvent:
    warehouse: str
    date_from: str  # ISO, первый пропущенный рабочий день
    date_to: str  # ISO, последний пропущенный рабочий день
    days: int  # сколько рабочих дней склада пропущено
    dates: tuple[str, ...] = ()  # сами пропущенные рабочие дни (ISO)


def _parse(value: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def find_gaps(lines: Iterable[dict[str, Any]]) -> list[GapEvent]:
    """Пропуски по складам за весь период выгрузки (от первой до последней даты продаж)."""
    days: dict[str, set[dt.date]] = defaultdict(set)
    for line in lines:
        d = _parse(line.get("order_date"))
        if d is not None and line.get("warehouse") is not None:
            days[str(line["warehouse"])].add(d)
    if not days:
        return []
    lo = min(min(v) for v in days.values())
    hi = max(max(v) for v in days.values())
    weeks = ((hi - lo).days + 1) / 7
    any_sales = set().union(*days.values())

    events: list[GapEvent] = []
    for wh, have in sorted(days.items()):
        workdays = {w for w in range(7) if sum(1 for d in have if d.weekday() == w) >= WORKDAY_SHARE * weeks}
        run: list[dt.date] = []
        d = lo
        while d <= hi + dt.timedelta(days=1):  # шаг за край закрывает последний пропуск
            missing = d <= hi and d.weekday() in workdays and d not in have
            holiday = len(days) > 1 and d not in any_sales
            if missing and not holiday:
                run.append(d)
            elif d > hi or (d.weekday() in workdays and not holiday):
                if len(run) >= MIN_DAYS:
                    events.append(
                        GapEvent(
                            wh, run[0].isoformat(), run[-1].isoformat(), len(run), tuple(x.isoformat() for x in run)
                        )
                    )
                run = []
            d += dt.timedelta(days=1)
    return events
