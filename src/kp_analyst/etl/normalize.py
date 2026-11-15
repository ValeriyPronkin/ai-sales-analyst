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
class PlanColumns:
    """Как читать файл плана (I-06): роль колонки → начало заголовка; единицы суммы → множитель к рублям."""

    roles: dict[str, str]
    units: dict[str, float]


def _lookup(table: dict[str, str], raw: Any) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    return table.get(norm_key(str(raw)))


@dataclass(frozen=True)
class Dictionaries:
    regions: dict[str, str]  # нормализованный ключ → каноническое имя
    status: StatusRules
    categories: dict[str, str] = field(default_factory=dict)
    channels: dict[str, str] = field(default_factory=dict)
    flags: dict[str, bool] = field(default_factory=dict)
    plan: PlanColumns | None = None
    caveat_min_share: float = 0.01  # П-9: порог оговорок в тексте ответа, доля итога среза
    churn_window_months: int = 3  # П-21: «ушёл» — нет покупок столько месяцев (I-09: окно — параметр)
    returns_note_share: float = 0.05  # D-72: возвраты больше этой доли отгрузок — оговорка о плане периода
    not_computed: dict[str, str] = field(default_factory=dict)  # задание 12: показатель → поля выгрузки
    mass_units: dict[str, float] = field(default_factory=dict)  # П-16: единица → множитель к кг
    pack_units: tuple[str, ...] = ()
    weight_grams_above: float = 20.0

    def region(self, raw: Any) -> str | None:
        return _lookup(self.regions, raw)

    def category(self, raw: Any) -> str | None:
        return _lookup(self.categories, raw)

    def channel(self, raw: Any) -> str | None:
        return _lookup(self.channels, raw)

    def flag(self, raw: Any) -> bool | None:
        if raw is None or str(raw).strip() == "":
            return None
        return self.flags.get(norm_key(str(raw)))


def load_dictionaries(path: Path | None = None) -> Dictionaries:
    path = path or Path(os.environ.get("KP_DICTIONARIES", str(DEFAULT_DICTIONARIES)))
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    regions = _synonyms(raw["regions"], "регионов")
    categories = _synonyms(raw.get("categories", {}), "категорий")
    channels = _synonyms(raw.get("channels", {}), "каналов")
    flags: dict[str, bool] = {}
    for name, value in (("yes", True), ("no", False)):
        for variant in raw.get("flags", {}).get(name, []):
            flags[norm_key(str(variant))] = value
    plan_raw = raw.get("plan")
    plan = (
        PlanColumns(
            roles={k: str(v).casefold() for k, v in plan_raw.items() if k != "units"},
            units={str(k).casefold(): float(v) for k, v in plan_raw.get("units", {}).items()},
        )
        if plan_raw
        else None
    )
    st = raw["status"]
    rules = StatusRules(
        shipped=frozenset(int(x) for x in st["shipped"]),
        cancelled=frozenset(int(x) for x in st["cancelled"]),
        test=frozenset(int(x) for x in st["test"]),
        empty_is_revenue=bool(st["empty_is_revenue"]),
        **({"labels": {str(k): str(v) for k, v in st["labels"].items()}} if "labels" in st else {}),
    )
    answer = raw.get("answer", {})
    return Dictionaries(
        regions=regions,
        status=rules,
        categories=categories,
        channels=channels,
        flags=flags,
        plan=plan,
        caveat_min_share=float(answer.get("caveat_min_share", 0.01)),
        churn_window_months=int(answer.get("churn_window_months", 3)),
        returns_note_share=float(answer.get("returns_note_share", 0.05)),
        not_computed={str(k): str(v) for k, v in (answer.get("not_computed") or {}).items()},
        mass_units={str(k): float(v) for k, v in raw.get("tonnage", {}).get("mass_units", {}).items()},
        pack_units=tuple(str(u) for u in raw.get("tonnage", {}).get("pack_units", [])),
        weight_grams_above=float(raw.get("tonnage", {}).get("grams_above", 20)),
    )


def _synonyms(table: dict[str, list[str]], what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for canonical, variants in table.items():
        for variant in [canonical, *variants]:
            key = norm_key(variant)
            if key in out and out[key] != canonical:
                raise ValueError(f"словарь {what}: «{variant}» указан у двух значений")
            out[key] = canonical
    return out
