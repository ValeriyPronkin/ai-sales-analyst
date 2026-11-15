"""Незакрытый период в конце выгрузки (задание 13, п.1). Только находка: строки и выручку не меняет.

Признак: в последние дни данных доля строк в одном статусе выручки в разы выше обычной для него, и этот статус не
бывает у возвращённых заказов. Так выглядят заказы, которые ещё не отгружены: к концу выгрузки они копятся, потом
переходят в «отгружено» или отменяются. Тогда последний месяц не закрыт — сравнивать его с прошлыми рано.

Коды статусов в выгрузке не описаны — какой статус «открытый», детектор выводит из данных, а не из списка (D-11).
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections.abc import Iterable
from dataclasses import dataclass

TAIL_FACTOR = 5.0  # доля в хвосте — во столько раз выше обычной
TAIL_MIN_SHARE = 0.3  # и не меньше трети строк дня
MIN_TAIL_DAYS = 3  # хвост не короче трёх дней с данными
HISTORY_GAP_DAYS = 30  # обычная доля — по дням раньше последних 30

PREFIX = "Период не закрыт"


@dataclass(frozen=True)
class OpenTail:
    status: str
    date_from: str
    date_to: str
    days: int
    share_tail: float  # средняя доля статуса в хвосте
    share_usual: float  # медиана доли раньше
    lines: int
    returns_ever: int  # возвратов по заказам этого статуса за всю историю


def find_open_tail(
    daily: Iterable[tuple[str, str, int]], returns_by_status: dict[str, int] | None = None
) -> OpenTail | None:
    """daily: (дата ISO, статус, строк) по статусам выручки. Возвращает самый выраженный хвост или None."""
    by_day: dict[str, dict[str, int]] = {}
    for d, status, n in daily:
        by_day.setdefault(d, {})[str(status)] = by_day.get(d, {}).get(str(status), 0) + int(n)
    days = sorted(by_day)
    if len(days) < MIN_TAIL_DAYS + 10:
        return None
    last = dt.date.fromisoformat(days[-1])
    cutoff = (last - dt.timedelta(days=HISTORY_GAP_DAYS)).isoformat()
    statuses = {s for v in by_day.values() for s in v}
    best: OpenTail | None = None
    for s in sorted(statuses):
        share = {d: by_day[d].get(s, 0) / max(1, sum(by_day[d].values())) for d in days}
        hist = [share[d] for d in days if d < cutoff]
        if len(hist) < 10:
            continue
        usual = statistics.median(hist)
        threshold = max(TAIL_FACTOR * usual, TAIL_MIN_SHARE)
        tail: list[str] = []
        for d in reversed(days):
            if share[d] >= threshold:
                tail.append(d)
            else:
                break
        if len(tail) < MIN_TAIL_DAYS:
            continue
        returns = (returns_by_status or {}).get(s, 0)
        if returns:
            continue  # у статуса бывают возвраты — значит, заказ уже отгружен: это не «открытый» статус
        cand = OpenTail(
            status=s,
            date_from=tail[-1],
            date_to=tail[0],
            days=len(tail),
            share_tail=round(statistics.fmean(share[d] for d in tail), 3),
            share_usual=round(usual, 3),
            lines=sum(by_day[d].get(s, 0) for d in tail),
            returns_ever=returns,
        )
        if best is None or cand.lines > best.lines:
            best = cand
    return best
