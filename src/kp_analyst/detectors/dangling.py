"""Незнакомые и висячие значения (I-05, D-7). Ничего не исправляет и на выручку не влияет — только находки.

- Значение региона не из словаря синонимов — подсказка сопоставления: ближайшее написание из словаря (сходство
  строк после нормализации ключа, без знаков и «г.»). Человек подтверждает и добавляет написание в словарь —
  без правки кода (D-7).
- Код менеджера вне справочника (в продажах и в CRM) — подсказка: в каком регионе по CRM его клиенты.
- Пустой код менеджера в продажах.
Ни значений, ни кодов в коде нет (D-11).
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

from kp_analyst.etl.normalize import norm_key

MIN_SIMILARITY = 0.75
_NOISE = re.compile(r"[^\w]+")
_CITY_PREFIX = re.compile(r"^(г|гор|город)\b\.?\s*")


def _core(value: str) -> str:
    key = norm_key(value)
    return _NOISE.sub("", _CITY_PREFIX.sub("", key))


def suggest(raw: Any, known: dict[str, str]) -> str | None:
    """Ближайшее каноническое значение для незнакомого написания (known: нормализованный ключ → каноническое)."""
    if raw is None or not str(raw).strip():
        return None
    target = _core(str(raw))
    best, best_score = None, 0.0
    for key, canonical in known.items():
        score = difflib.SequenceMatcher(None, target, _core(key)).ratio()
        if score > best_score:
            best, best_score = canonical, score
    return best if best_score >= MIN_SIMILARITY else None


def code_regions(clients: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Код менеджера → регион(ы) его клиентов по CRM, самый частый первым («Регион», «Регион, Другой»)."""
    by_code: dict[str, Counter[str]] = {}
    for c in clients:
        code = c.get("manager_code")
        if code is None or not str(code).strip():
            continue
        by_code.setdefault(str(code), Counter())[c.get("region_norm") or "регион не определён"] += 1
    return {code: ", ".join(r for r, _n in cnt.most_common(2)) for code, cnt in by_code.items()}


def code_hint(code: str, regions: dict[str, str]) -> str:
    where = regions.get(code)
    return f"нет в справочнике менеджеров; клиенты кода в CRM: {where}" if where else "нет в справочнике менеджеров"
