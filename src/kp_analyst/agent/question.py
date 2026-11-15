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
    kind: str = "month"  # month | quarter; у квартала chosen/others/absent — «ГГГГ-ММ..ГГГГ-ММ»

    @property
    def first_month(self) -> str:
        return self.chosen.split("..")[0]

    def absent_line(self, last_date: str | None) -> str | None:
        """Первая строка ответа от кода: «Год не указан. Ноября 2026 в данных нет, выгрузка до 31.10.2026; …»."""
        if not self.absent or self.from_context:
            return None
        until = f", выгрузка до {_ru_date(last_date)}" if last_date else ""
        y = self.chosen[:4]
        if self.kind == "quarter":
            return (
                f"Год не указан. {self.name}а {self.absent[:4]} в данных нет целиком{until}; "
                f"{self.name} {y} — считаю его."
            )
        m = self.chosen[5:7]
        return (
            f"Год не указан. {GENITIVE[int(m)].capitalize()} {self.absent[:4]} в данных нет{until}; "
            f"{self.name} {y} — считаю его."
        )

    @property
    def _what(self) -> str:
        return "квартал" if self.kind == "quarter" else "месяц"

    def hint(self) -> str:
        if self.from_context:
            return (
                f"В вопросе {self._what} без года: {self.name}. Это уточнение к прошлому вопросу — бери год оттуда: "
                f"{self.chosen}."
            )
        if self.absent and not self.others:
            return (
                f"В вопросе {self._what} без года: {self.name}. За {self.absent} данных нет — выгрузка кончается "
                f"раньше; в данных он есть только как {self.chosen} — считай его. "
                f"Строку о допущении («{self.absent} нет, считаю {self.chosen}») код добавит сам — не повторяй её, "
                f"но в ответе назови период {self.chosen}."
            )
        if not self.others:
            return (
                f"В вопросе {self._what} без года: {self.name}. В данных он есть только как {self.chosen} — считай его "
                f"и в первой строке ответа напиши: «Год не указан — считаю {self.chosen}»."
            )
        other = ", ".join(self.others)
        return (
            f"В вопросе {self._what} без года: {self.name}. В данных он есть за несколько лет: {self.chosen}, {other}. "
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
    """Первый месяц, названный без года, если в вопросе год не назван вовсе («к прошлому году» — база сравнения,
    а не год месяца)."""
    question = _AS_BASE.sub(" ", question)
    if not coverage_from or not coverage_to or _YEAR_RE.search(question):
        return None
    m = _MONTH_RE.search(question)
    if not m:
        return quarter_without_year(question, coverage_from, coverage_to)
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


# Квартал без года (D-51): «третий квартал», «3 квартал», «III квартал», «Q3», «в третьем квартале»
_QUARTER_WORDS = {"перв": 1, "втор": 2, "трет": 3, "четв": 4, "i": 1, "ii": 2, "iii": 3, "iv": 4}
_QUARTER_RE = re.compile(
    r"(?<![а-яёa-z\d])(?:([1-4])|(iv|iii|ii|i)|(перв|втор|трет|четв[её]рт)[а-яё]*)[\s-]*(?:-?[а-яё]{1,2}\s+)?"
    r"квартал[а-яё]*|(?<![a-zа-яё])q([1-4])(?![\d])",
    re.IGNORECASE,
)
QUARTER_NAMES = ["", "I квартал", "II квартал", "III квартал", "IV квартал"]


def _quarter_number(m: re.Match[str]) -> int:
    if m.group(1) or m.group(4):
        return int(m.group(1) or m.group(4))
    key = (m.group(2) or m.group(3) or "").lower().replace("ё", "е")
    return next(n for k, n in _QUARTER_WORDS.items() if key.startswith(k) and (len(k) > 2 or key == k))


def quarter_without_year(question: str, coverage_from: str | None, coverage_to: str | None) -> MonthAssumption | None:
    """Квартал без года — как месяц (D-31, D-47): последний квартал, целиком лежащий в данных; если этот квартал
    в последнем году данных не закончился в выгрузке — отметка absent (строку о нём пишет код)."""
    question = _AS_BASE.sub(" ", question)
    if not coverage_from or not coverage_to or _YEAR_RE.search(question):
        return None
    m = _QUARTER_RE.search(question)
    if not m:
        return None
    q = _quarter_number(m)
    first, last = 3 * q - 2, 3 * q
    spans = []
    for year in range(int(coverage_from[:4]), int(coverage_to[:4]) + 1):
        a, b = f"{year:04d}-{first:02d}", f"{year:04d}-{last:02d}"
        if a >= coverage_from and b <= coverage_to:
            spans.append(f"{a}..{b}")
    if not spans:
        return None
    spans.sort(reverse=True)
    latest_last = f"{coverage_to[:4]}-{last:02d}"
    absent = f"{coverage_to[:4]}-{first:02d}..{latest_last}" if latest_last > coverage_to else None
    return MonthAssumption(QUARTER_NAMES[q], spans[0], tuple(spans[1:]), absent=absent, kind="quarter")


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
    return MonthAssumption(found.name, same_year, (), from_context=True, kind=found.kind)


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


# --- год словами (задание 13, п.4): «в марте двадцать пятого» — 2025, «в марте прошлого» — прошлого года ----------

_ORD = {"перв": 1, "втор": 2, "трет": 3, "четв": 4, "пят": 5, "шест": 6, "седьм": 7, "восьм": 8, "девят": 9}
_YEAR_WORDS = re.compile(
    r"(?<![а-яё])двадцат[ьи]\s+(перв|втор|трет|четв[её]рт|пят|шест|седьм|восьм|девят)[а-яё]*", re.IGNORECASE
)
_MONTH_REL = re.compile(
    r"((?:январ|феврал|март|апрел|ма[йея]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-яё]*\s+"
    r"(?:прошлого|позапрошлого|этого|текущего|прошлом|этом))(?!\s+год)",
    re.IGNORECASE,
)


def normalize_year_words(question: str) -> str:
    """Год словами → цифрами: «двадцать пятого (года)» → «2025 (года)»; «в марте прошлого» → «в марте прошлого года»."""
    q = _YEAR_WORDS.sub(lambda m: f"202{_ord(m.group(1))}", question)
    return _MONTH_REL.sub(lambda m: m.group(1) + " года", q)


def _ord(word: str) -> int:
    w = word.lower()
    for stem, n in _ORD.items():
        if w.startswith(stem):
            return n
    return 0


# --- контекст только в уточнении (П-20, D-54) ----------------------------------------------------------------

_FOLLOWUP_START = re.compile(
    r"^\s*(?:а|и|ну\s+а|тогда|а\s+если|ещё|еще|также|а\s+ещё|а\s+еще)(?:[\s,]|$)", re.IGNORECASE
)
# отсылки к прошлому ответу; «этого года», «этот месяц» — указание периода, не отсылка
_TIME_THIS = re.compile(r"\b(?:эт|текущ)\w*\s+(?:год|месяц|квартал|недел)\w*", re.IGNORECASE)
_ANAPHORA = re.compile(
    r"(?<![а-яё])(?:её|ее|его|их|они|них|ним|ними|ней|нём|нем|нему|им|этот|эта|это|эти|этого|этой|этих|этим|этому|"
    r"этими|этом|"
    r"те|тех|тем|теми|тот|та|ту|того|такие|таких|таким|такими|там|тогда|"
    r"тот\s+же|та\s+же|те\s+же|там\s+же|тогда\s+же|ушедш\w*|оставш\w*|из\s+них|у\s+них)(?![а-яё])",
    re.IGNORECASE,
)
FOLLOWUP_SHORT_WORDS = 3


def inherits_context(question: str) -> bool:
    """Наследует ли вопрос контекст прошлого: уточнение («а…», «и…», «ещё…»), отсылка («её», «из ушедших»,
    «этот сбой») или очень короткий вопрос. Полный самостоятельный вопрос — новый разговор (П-20)."""
    if _FOLLOWUP_START.match(question) or len(question.split()) <= FOLLOWUP_SHORT_WORDS:
        return True
    return bool(_ANAPHORA.search(_TIME_THIS.sub(" ", question)))


# --- относительные периоды от сегодняшней даты (П-15, D-54) ---------------------------------------------------

_REL_MONTH = re.compile(
    r"(?<![а-яё])(позапрошл|прошл|прошедш|предыдущ|эт|текущ)\w*\s+месяц\w*|(?<![а-яё])в\s+этом\s+месяце", re.IGNORECASE
)
_REL_YEAR = re.compile(
    r"(?<![а-яё])(позапрошл|прошл|прошедш|предыдущ|эт|текущ)\w*\s+год\w*|в\s+этом\s+году", re.IGNORECASE
)
_REL_QUARTER = re.compile(r"(?<![а-яё])(позапрошл|прошл|прошедш|предыдущ|эт|текущ)\w*\s+квартал\w*", re.IGNORECASE)


_AS_BASE = re.compile(
    r"(?<![а-яё])(?:к|против|относительно|по\s+сравнению\s+с|в\s+сравнении\s+с|с|со)\s+"
    r"(?:позапрошл|прошл|прошедш|предыдущ)\w*\s+(?:год|месяц|квартал)\w*",
    re.IGNORECASE,
)


def _shift_month(ym: str, n: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1 + n
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def _back(word: str | None) -> int:
    w = (word or "эт").lower()
    return 2 if w.startswith("позапрошл") else (1 if w.startswith(("прошл", "прошедш", "предыдущ")) else 0)


@dataclass(frozen=True)
class RelativePeriod:
    """«Прошлый месяц», «этот год» — от сегодняшней даты, а не от конца данных (П-15). Период считает код."""

    phrase: str
    month_from: str
    month_to: str
    asked_from: str  # как понят вопрос до обрезки по данным
    asked_to: str
    today: str  # ГГГГ-ММ-ДД

    def hint(self) -> str:
        span = self.month_from if self.month_from == self.month_to else f"{self.month_from}..{self.month_to}"
        return (
            f"«{self.phrase}» считается от сегодняшней даты ({_ru(self.today)}), а не от конца данных: это {span}. "
            f"Считай за {span}; если сравниваешь «к прошлому», база — такой же период перед ним."
        )

    def absent_line(self, last_date: str | None) -> str | None:
        """Первая строка от кода, если периода вопроса в данных нет целиком."""
        if (self.month_from, self.month_to) == (self.asked_from, self.asked_to):
            return None
        until = f", выгрузка до {_ru(last_date)}" if last_date else ""
        asked = self.asked_from if self.asked_from == self.asked_to else f"{self.asked_from}..{self.asked_to}"
        took = self.month_from if self.month_from == self.month_to else f"{self.month_from}..{self.month_to}"
        if self.month_to < self.asked_from:  # периода нет вовсе — взят последний такой же длины
            return f"«{self.phrase}» — это {asked}; в данных его нет{until}; считаю последний доступный: {took}."
        return f"«{self.phrase}» — это {asked}; в данных есть только {took}{until}."


def _ru(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}"


def relative_period(
    question: str, today: str, coverage_from: str | None, coverage_to: str | None
) -> RelativePeriod | None:
    """Относительный период вопроса → месяцы. Нет в данных — последний доступный такой же длины (с оговоркой)."""
    if not coverage_from or not coverage_to:
        return None
    # «к прошлому году», «против прошлого месяца», «по сравнению с …» — база сравнения, а не период вопроса
    question = _AS_BASE.sub(" ", question)
    now = today[:7]
    m = _REL_MONTH.search(question)
    if m:
        a = b = _shift_month(now, -_back(m.group(1)))
    else:
        m = _REL_QUARTER.search(question)
        if m:
            q0 = f"{now[:4]}-{(int(now[5:7]) - 1) // 3 * 3 + 1:02d}"
            a = _shift_month(q0, -3 * _back(m.group(1)))
            b = _shift_month(a, 2)
        else:
            m = _REL_YEAR.search(question)
            if not m:
                return None
            year = int(now[:4]) - _back(m.group(1))
            month = _MONTH_RE.search(question)
            if month:
                num = next(n for stem, n in MONTH_STEMS if re.fullmatch(stem, month.group(1).lower()))
                a = b = f"{year:04d}-{num:02d}"
            else:
                a, b = f"{year:04d}-01", min(f"{year:04d}-12", now)
    phrase = m.group(0).strip()
    fa, fb = max(a, coverage_from), min(b, coverage_to)
    if fa > fb:  # периода нет в данных — последний доступный такой же длины
        n = (int(b[:4]) - int(a[:4])) * 12 + int(b[5:7]) - int(a[5:7])
        fb = coverage_to
        fa = max(_shift_month(fb, -n), coverage_from)
    return RelativePeriod(phrase, fa, fb, a, b, today)
