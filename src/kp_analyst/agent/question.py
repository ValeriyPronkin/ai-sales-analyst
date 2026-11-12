"""Разбор вопроса до модели: месяц без года (D-31).

«Сколько Самара наторговала в феврале?» — в данных два февраля. Код находит такие месяцы, выбирает
последний в данных и требует от модели назвать допущение и дать другой год одной строкой.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MONTH_STEMS: list[tuple[str, int]] = [
    (r"январ\w*", 1),
    (r"феврал\w*", 2),
    (r"март\w*", 3),
    (r"апрел\w*", 4),
    (r"ма[йяе]", 5),
    (r"июн\w*", 6),
    (r"июл\w*", 7),
    (r"август\w*", 8),
    (r"сентябр\w*", 9),
    (r"октябр\w*", 10),
    (r"ноябр\w*", 11),
    (r"декабр\w*", 12),
]
MONTH_NAMES = [
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
]
_MONTH_RE = re.compile(r"(?<![а-яё])(" + "|".join(s for s, _ in MONTH_STEMS) + r")(?![а-яё])", re.IGNORECASE)
# Год назван: 2025, 2026-02, «этого/прошлого года», «в текущем году»
_YEAR_RE = re.compile(
    r"\b(?:19|20)\d{2}\b|(?:эт\w*|текущ\w*|прошл\w*|позапрошл\w*|следующ\w*)\s+год\w*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MonthAssumption:
    name: str  # «февраль»
    chosen: str  # ГГГГ-ММ — последний такой месяц в данных
    others: tuple[str, ...]  # другие годы с этим месяцем в данных, от новых к старым

    def hint(self) -> str:
        if not self.others:
            return (
                f"В вопросе месяц без года: {self.name}. В данных он есть только как {self.chosen} — считай его "
                f"и в первой строке ответа напиши: «Год не указан — считаю {self.chosen}»."
            )
        other = ", ".join(self.others)
        return (
            f"В вопросе месяц без года: {self.name}. В данных он есть за несколько лет: {self.chosen}, {other}. "
            f"Считай {self.chosen} (последний) и в первой строке ответа напиши: "
            f"«Год не указан — считаю {self.chosen}». "
            f"В конце дай вариант за {other} одной строкой — для этого вызови инструмент и за {other}."
        )


def _months_in(coverage_from: str, coverage_to: str) -> list[str]:
    y, m = int(coverage_from[:4]), int(coverage_from[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= coverage_to:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def month_without_year(question: str, coverage_from: str | None, coverage_to: str | None) -> MonthAssumption | None:
    """Первый месяц, названный без года, если в вопросе год не назван вовсе."""
    if not coverage_from or not coverage_to or _YEAR_RE.search(question):
        return None
    m = _MONTH_RE.search(question)
    if not m:
        return None
    word = m.group(1).lower()
    num = next(n for stem, n in MONTH_STEMS if re.fullmatch(stem, word))
    candidates = [ym for ym in _months_in(coverage_from, coverage_to) if int(ym[5:7]) == num]
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return MonthAssumption(MONTH_NAMES[num], candidates[0], tuple(candidates[1:]))


def missing_years(answer: str, assumption: MonthAssumption) -> list[str]:
    """Каких месяцев из допущения нет в ответе (по году): выбранный обязателен, другие — одной строкой."""
    missing = []
    for ym in (assumption.chosen, *assumption.others):
        if ym[:4] not in answer:
            missing.append(ym)
    return missing
