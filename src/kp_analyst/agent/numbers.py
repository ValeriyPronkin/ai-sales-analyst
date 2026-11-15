"""Guard «числа без данных» (D-8, D-29).

Каждое число в ответе модели должно найтись среди чисел из результатов инструментов (или в вопросе)
с точностью до того, как оно записано: «6,38 млн» сверяется с половиной единицы последнего знака.
Не проверяются: даты и месяцы, годы, коды вида `D-20` и `client#12`, целые до 10 («3 месяца», «топ-5»).
Производные числа (доли, изменения) считает инструмент и возвращает явно — модель их не выводит.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_DATE = re.compile(
    r"\b\d{4}-\d{2}(?:-\d{2})?\b|\b\d{1,2}\.\d{1,2}\.\d{2,4}\b"
    # «25.09», «к 18.10» — день.месяц без года (I-16); «19–25.10» — первый день диапазона дат
    r"|\b(?:0[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])\b(?![.,]?\d)"
    r"|\b(?:[1-9]|[12]\d|3[01])(?=[–-](?:0[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])\b)"
    # «с 22 по 31.10», «с 1 до 15.10» — первый день диапазона словами (задание 15, п.3)
    r"|(?<=[сС]\s)(?:[1-9]|[12]\d|3[01])(?=\s+(?:по|до)\s+(?:0?[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])\b)"
    r"|(?<=[сС]\s)(?:[1-9]|[12]\d|3[01])(?=\s+(?:по|до)\s+(?:[1-9]|[12]\d|3[01])\s+(?:января|февраля|марта"
    r"|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b)"
    # «25 октября», «1–25 октября» — день перед названием месяца
    r"|\b(?:[1-9]|[12]\d|3[01])(?:[–-](?:[1-9]|[12]\d|3[01]))?(?=\s+(?:января|февраля|марта|апреля|мая|июня|июля"
    r"|августа|сентября|октября|ноября|декабря)\b)"
)
_CODE = re.compile(r"[A-Za-zА-Яа-яЁё]+[#-]\d[\w-]*|#\d[\w-]*")
_SP = r"[   ]"
_NUM = re.compile(
    r"(?<![\w.,])"
    rf"(?P<int>\d{{1,3}}(?:{_SP}\d{{3}})+|\d{{1,3}}(?:,\d{{3}}){{2,}}|\d{{1,3}}(?:,\d{{3}})+(?=\.\d)|\d+)"
    r"(?:[.,](?P<frac>\d+))?"
    r"(?!\w)"
    r"(?:\s*(?P<suf>%|процент\w*|млрд\w*|миллиард\w*|млн\w*|миллион\w*|тыс\w*))?",
    re.IGNORECASE,
)
_RANGE_GAP = re.compile(r"\s*(?:→|->|–|—|-|до)\s*")
_MULT = {"млрд": 1e9, "миллиард": 1e9, "млн": 1e6, "миллион": 1e6, "тыс": 1e3}
SMALL_INT = 10
YEARS = range(1900, 2101)


@dataclass(frozen=True)
class Number:
    raw: str
    start: int
    end: int
    candidates: tuple[tuple[float, float], ...]  # (значение, допуск)
    percent: bool


def _mult(suffix: str | None) -> float:
    if not suffix:
        return 1.0
    low = suffix.lower()
    for key, mult in _MULT.items():
        if low.startswith(key):
            return mult
    return 1.0  # процент


def _blank(text: str, pattern: re.Pattern[str]) -> str:
    return pattern.sub(lambda m: " " * len(m.group(0)), text)


_MONTH_BEFORE = re.compile(
    r"(?:январ|феврал|март|апрел|ма[йяе]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-яё]*\s+$", re.IGNORECASE
)


def extract_numbers(text: str, *, skip_trivial: bool = True) -> list[Number]:
    """Числа в тексте. skip_trivial — пропускать годы и мелкие целые (для ответа; для источников — нет)."""
    scrubbed = _blank(_blank(text, _DATE), _CODE)
    out: list[Number] = []
    matches = list(_NUM.finditer(scrubbed))
    for i, m in enumerate(matches):
        int_raw, frac, suf = m.group("int"), m.group("frac"), m.group("suf")
        digits = re.sub(rf"{_SP}|,", "", int_raw)
        mult = _mult(suf)
        # «1,17 → 0,79 млн», «1,17–0,79 млн»: число без единицы перед стрелкой или тире берёт единицу следующего
        # (так пишут по-русски; 08_recheck, D-65)
        # год после месяца («февраль 2026 — 26,05 млн») — дата, а не начало диапазона (I-13)
        after_month = bool(_MONTH_BEFORE.search(scrubbed[max(0, m.start() - 20) : m.start()]))
        if skip_trivial and after_month and not frac and not suf and int(digits) in YEARS:
            continue
        if not suf and i + 1 < len(matches) and _RANGE_GAP.fullmatch(scrubbed[m.end() : matches[i + 1].start()]):
            nxt = matches[i + 1].group("suf")
            if nxt and _mult(nxt) > 1:
                suf, mult = nxt, _mult(nxt)
        is_pct = bool(suf) and mult == 1.0
        if skip_trivial and not frac and not suf:
            n = int(digits)
            if n <= SMALL_INT or n in YEARS:
                continue
        cands: list[tuple[float, float]] = []
        if frac:
            unit = 10.0 ** -len(frac) * mult
            cands.append((float(f"{digits}.{frac}") * mult, unit / 2))
            # «1,234» без пробелов может быть и тысячами в англ. записи
            if len(frac) == 3 and "," in m.group(0) and not suf and len(digits) <= 3:
                cands.append((float(digits + frac), 0.5))
        else:
            trailing = len(digits) - len(digits.rstrip("0")) if digits.strip("0") else 0
            # «примерно 50 клиентов»: допуск ±5 совпадал со случайным полем (заказов строки — 48), и выдуманное
            # число проходило (задание 11, п.1). Целое меньше 1000 без единицы — счёт, сверяется точно.
            if not suf and int(digits) < 1000:
                trailing = 0
            unit = 10.0**trailing * mult if not suf else mult
            cands.append((float(digits) * mult, unit / 2))
        out.append(Number(m.group(0).strip(), m.start(), m.end(), tuple(cands), is_pct))
    return out


def collect_sources(values: Iterable[Any]) -> list[float]:
    """Все числа из результатов инструментов: числовые поля и числа внутри строк (оговорки паспорта)."""
    found: list[float] = []

    def walk(v: Any) -> None:
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, int | float):
            if math.isfinite(v):
                found.append(abs(float(v)))
        elif isinstance(v, str):
            for n in extract_numbers(v, skip_trivial=False):
                found.extend(abs(c[0]) for c in n.candidates)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list | tuple):
            for x in v:
                walk(x)

    for value in values:
        walk(value)
    return found


def unverified_numbers(text: str, sources: list[float]) -> list[Number]:
    """Числа ответа, которых нет в источниках с точностью до записи."""
    bad: list[Number] = []
    for num in extract_numbers(text):
        ok = any(abs(abs(v) - s) <= tol + 1e-9 * max(1.0, s) for v, tol in num.candidates for s in sources)
        if not ok:
            bad.append(num)
    return bad


UNVERIFIED_MARK = " [не подтверждено]"


def mark_unverified(text: str, bad: list[Number]) -> str:
    for num in sorted(bad, key=lambda n: n.start, reverse=True):
        end = num.start + len(text[num.start : num.end].rstrip())
        text = text[:end] + UNVERIFIED_MARK + text[end:]
    return text
