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
GENITIVE = [
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


def _ru_date(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}"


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
    from_context: bool = False  # год взят из прошлого вопроса разговора
    absent: str | None = None  # ГГГГ-ММ этого месяца в последнем году данных, если он позже конца выгрузки (O-11)

    def absent_line(self, last_date: str | None) -> str | None:
        """Первая строка ответа от кода: «Год не указан. Ноября 2026 в данных нет, выгрузка до 31.10.2026; …»."""
        if not self.absent or self.from_context:
            return None
        until = f", выгрузка до {_ru_date(last_date)}" if last_date else ""
        y, m = self.chosen.split("-")
        return (
            f"Год не указан. {GENITIVE[int(m)].capitalize()} {self.absent[:4]} в данных нет{until}; "
            f"{self.name} {y} — считаю его."
        )

    def hint(self) -> str:
        if self.from_context:
            return (
                f"В вопросе месяц без года: {self.name}. Это уточнение к прошлому вопросу — бери год оттуда: "
                f"{self.chosen}."
            )
        if self.absent and not self.others:
            return (
                f"В вопросе месяц без года: {self.name}. За {self.absent} данных нет — выгрузка кончается раньше; "
                f"в данных он есть только как {self.chosen} — считай его. Строку о допущении («{self.absent} нет, "
                f"считаю {self.chosen}») код добавит сам — не повторяй её, но в ответе назови период {self.chosen}."
            )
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
    # Этот месяц в последнем году данных ещё не наступил в выгрузке — сказать, что его нет, а не молча взять прошлый
    latest = f"{coverage_to[:4]}-{num:02d}"
    absent = latest if latest > coverage_to else None
    return MonthAssumption(MONTH_NAMES[num], candidates[0], tuple(candidates[1:]), absent=absent)


def missing_years(answer: str, assumption: MonthAssumption) -> list[str]:
    """Каких месяцев из допущения нет в ответе (по году): выбранный обязателен, другие — одной строкой.

    Год из прошлого вопроса не требуем: его показывает строка «Понял как», которую пишет код.
    """
    if assumption.from_context:
        return []
    missing = []
    # при отсутствующем месяце выбранный год называет строка от кода (absent_line)
    required = assumption.others if assumption.absent else (assumption.chosen, *assumption.others)
    for ym in required:
        if ym[:4] not in answer:
            missing.append(ym)
    return missing


# --- разговор с уточнениями (D-32) ---------------------------------------------------------------

# «А по Казани?», «А в марте?», «И за квартал?» — короткий вопрос, который опирается на прошлый
_FOLLOWUP_RE = re.compile(r"^\s*(?:а|и|ну\s+а|тогда|а\s+если)(?:[\s,]|$)", re.IGNORECASE)
FOLLOWUP_MAX_WORDS = 7

CLARIFY_TEXT = (
    "Понял как: уточнение, но прошлого вопроса в этом разговоре нет.\n\n"
    "Уточните, пожалуйста, что посчитать: показатель, город и период. "
    "Например: «Выручка Казани за февраль 2026»."
)


def looks_like_followup(question: str) -> bool:
    return bool(_FOLLOWUP_RE.match(question)) and len(question.split()) <= FOLLOWUP_MAX_WORDS


def month_from_context(
    question: str, context_month: str | None, coverage_from: str | None, coverage_to: str | None
) -> MonthAssumption | None:
    """«А в марте?» после вопроса о феврале 2026 → март 2026: год берём из прошлого вопроса, если он есть в данных."""
    found = month_without_year(question, coverage_from, coverage_to)
    if not found or not context_month:
        return found
    year = context_month[:4]
    same_year = next((ym for ym in (found.chosen, *found.others) if ym.startswith(year)), None)
    if same_year is None:
        return found
    return MonthAssumption(found.name, same_year, (), from_context=True)


# --- сезон без года (D-38): «с лета», «летом», «за весну» → последний такой сезон в данных --------------------

SEASONS = {  # основа слова → (название, первый месяц, число месяцев)
    "лет": ("лето", 6, 3),
    "весн": ("весна", 3, 3),
    "весен": ("весна", 3, 3),
    "осен": ("осень", 9, 3),
    "зим": ("зима", 12, 3),
}
_SEASON_RE = re.compile(
    r"(?<![а-яё])(с|со|за|после|до)?\s*(лет|весн|весен|осен|зим)(?:о|а|ом|ой|у|е|ы|ним|ний|няя|ой)?(?![а-яё])",
    re.IGNORECASE,
)


def _add_months(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1 + n
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def season_hint(question: str, coverage_from: str | None, coverage_to: str | None) -> str | None:
    """Подсказка модели: какой сезон без года имеется в виду. «С лета» — от начала последнего лета до конца данных."""
    if not coverage_from or not coverage_to or _YEAR_RE.search(question):
        return None
    m = _SEASON_RE.search(question)
    if not m:
        return None
    name, first, length = SEASONS[m.group(2).lower()]
    year = int(coverage_to[:4])
    start = f"{year:04d}-{first:02d}"
    while start > coverage_to:  # последний такой сезон, который начался в данных
        year -= 1
        start = f"{year:04d}-{first:02d}"
    if start < coverage_from:
        return None
    end = min(_add_months(start, length - 1), coverage_to)
    if (m.group(1) or "").lower() in ("с", "со", "после"):
        return (
            f"В вопросе сезон без года: «{m.group(0).strip()}». Это последний такой сезон в данных: с {start} до конца "
            f"данных ({coverage_to}). База сравнения — предыдущий сезон: {_add_months(start, -length)}.."
            f"{_add_months(start, -1)}; периоды разной длины — сравнивай в среднем за месяц."
        )
    return f"В вопросе сезон без года: {name}. Это последний такой сезон в данных: {start}..{end}."
