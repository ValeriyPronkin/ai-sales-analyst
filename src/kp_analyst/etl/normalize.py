"""Нормализация значений. Без литералов из данных (D-11): справочники приходят из конфига."""

from __future__ import annotations

import datetime as dt
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.config import REPO_ROOT

DEFAULT_DICTIONARIES = REPO_ROOT / "config" / "dictionaries.toml"

_SPACES = re.compile(r"\s+")
# Классы форматов даты, а не конкретные даты: ISO и день.месяц.год.
_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_DMY = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})")


def norm_key(value: str) -> str:
    """Ключ для точного сравнения со справочником: регистр, ё→е, пробелы."""
    return _SPACES.sub(" ", value.replace("ё", "е").replace("Ё", "Е")).strip().casefold()


def parse_date(value: Any) -> tuple[str | None, str]:
    """Дата → (ISO или None, формат: iso | dmy | empty | unparsed)."""
    if value is None or str(value).strip() == "":
        return None, "empty"
    text = str(value).strip()
    for pattern, fmt in ((_ISO, "iso"), (_DMY, "dmy")):
        m = pattern.match(text)
        if not m:
            continue
        parts = m.groups()
        year, month, day = (parts[0], parts[1], parts[2]) if fmt == "iso" else (parts[2], parts[1], parts[0])
        try:
            return dt.date(int(year), int(month), int(day)).isoformat(), fmt
        except ValueError:
            return None, "unparsed"
    return None, "unparsed"


@dataclass(frozen=True)
class StatusRules:
    shipped: frozenset[int]
    cancelled: frozenset[int]
    test: frozenset[int]
    empty_is_revenue: bool
    labels: dict[str, str] = field(
        default_factory=lambda: {
            "shipped": "отгруженные",
            "cancelled": "отменённые",
            "test": "тестовые",
            "empty": "без статуса",
        }
    )

    def classify(self, status: Any) -> tuple[str, bool]:
        """Статус → (класс, входит ли в выручку). Неизвестный статус в выручку не входит (D-20)."""
        if status is None or str(status).strip() == "":
            return "empty", self.empty_is_revenue
        try:
            code = int(status)
        except (TypeError, ValueError):
            return "unknown", False
        if code in self.shipped:
            return "shipped", True
        if code in self.cancelled:
            return "cancelled", False
        if code in self.test:
            return "test", False
        return "unknown", False


@dataclass(frozen=True)
class Dictionaries:
    regions: dict[str, str]  # нормализованный ключ → каноническое имя
    status: StatusRules

    def region(self, raw: Any) -> str | None:
        if raw is None or str(raw).strip() == "":
            return None
        return self.regions.get(norm_key(str(raw)))


def load_dictionaries(path: Path | None = None) -> Dictionaries:
    path = path or Path(os.environ.get("KP_DICTIONARIES", str(DEFAULT_DICTIONARIES)))
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    regions: dict[str, str] = {}
    for canonical, variants in raw["regions"].items():
        for variant in [canonical, *variants]:
            key = norm_key(variant)
            if key in regions and regions[key] != canonical:
                raise ValueError(f"словарь регионов: «{variant}» указан у двух регионов")
            regions[key] = canonical
    st = raw["status"]
    rules = StatusRules(
        shipped=frozenset(int(x) for x in st["shipped"]),
        cancelled=frozenset(int(x) for x in st["cancelled"]),
        test=frozenset(int(x) for x in st["test"]),
        empty_is_revenue=bool(st["empty_is_revenue"]),
        **({"labels": {str(k): str(v) for k, v in st["labels"].items()}} if "labels" in st else {}),
    )
    return Dictionaries(regions=regions, status=rules)
