"""Загрузка и проверка конфига провайдеров LLM (D-14, D-24).

Конфиг не содержит ключей — только имена переменных окружения. Проверка падает, если у цены
нет даты или источника, а у провайдера по умолчанию нет описания.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "config" / "providers.toml"


class ConfigError(ValueError):
    """Конфиг неполный или противоречивый."""


@dataclass(frozen=True)
class Price:
    currency: str
    unit_tokens: int
    input_cache_hit: float
    input_cache_miss: float
    output: float
    offpeak_factor: float
    as_of: dt.date
    source: str


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str
    model: str
    price: Price
    base_url: str | None = None
    api_key_env: str | None = None
    ca_bundle: Path | None = None
    extra: dict[str, Any] | None = None

    def has_key(self) -> bool:
        """Есть ли ключ в окружении. Значение ключа наружу не отдаём."""
        return bool(self.api_key_env and os.environ.get(self.api_key_env))


@dataclass(frozen=True)
class Limits:
    per_question_rub: float
    per_day_rub: float
    per_night_rub: float
    night_start_msk: dt.time
    night_end_msk: dt.time
    # только из окружения, разово (#10): потолок на один процесс (прогон eval), в конфиг не пишется
    per_run_rub: float | None = None


@dataclass(frozen=True)
class Config:
    default_provider: str
    limits: Limits
    usd_rub: float
    usd_rub_as_of: dt.date
    usd_rub_source: str
    providers: dict[str, Provider]

    def provider(self, name: str | None = None) -> Provider:
        key = name or self.default_provider
        if key not in self.providers:
            raise ConfigError(f"провайдер не описан в конфиге: {key}")
        return self.providers[key]


_PRICE_FIELDS = ("currency", "unit_tokens", "input_cache_hit", "input_cache_miss", "output", "offpeak_factor")


def _require(section: dict[str, Any], key: str, where: str) -> Any:
    if key not in section or section[key] in ("", None):
        raise ConfigError(f"{where}: нет поля {key}")
    return section[key]


def _date(value: Any, where: str) -> dt.date:
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError as exc:
        raise ConfigError(f"{where}: дата не в формате YYYY-MM-DD: {value!r}") from exc


def _source(value: Any, where: str) -> str:
    text = str(value)
    if not (text.startswith("https://") or text.startswith("internal:")):
        raise ConfigError(f"{where}: источник должен быть https-ссылкой или internal:…, а не {text!r}")
    return text


def _price(raw: dict[str, Any], where: str) -> Price:
    values = {k: _require(raw, k, where) for k in _PRICE_FIELDS}
    if values["currency"] not in ("USD", "RUB"):
        raise ConfigError(f"{where}: валюта {values['currency']!r} не поддержана")
    for k in ("input_cache_hit", "input_cache_miss", "output"):
        if float(values[k]) < 0:
            raise ConfigError(f"{where}: отрицательная цена {k}")
    return Price(
        currency=str(values["currency"]),
        unit_tokens=int(values["unit_tokens"]),
        input_cache_hit=float(values["input_cache_hit"]),
        input_cache_miss=float(values["input_cache_miss"]),
        output=float(values["output"]),
        offpeak_factor=float(values["offpeak_factor"]),
        as_of=_date(_require(raw, "as_of", where), f"{where}.as_of"),
        source=_source(_require(raw, "source", where), f"{where}.source"),
    )


def _provider(name: str, raw: dict[str, Any]) -> Provider:
    where = f"providers.{name}"
    kind = str(_require(raw, "kind", where))
    known = {"kind", "model", "price", "base_url", "api_key_env", "ca_bundle"}
    ca = raw.get("ca_bundle")
    provider = Provider(
        name=name,
        kind=kind,
        model=str(_require(raw, "model", where)),
        price=_price(_require(raw, "price", where), f"{where}.price"),
        base_url=raw.get("base_url"),
        api_key_env=raw.get("api_key_env"),
        ca_bundle=Path(ca).expanduser() if ca else None,
        extra={k: v for k, v in raw.items() if k not in known},
    )
    if kind != "mock" and not (provider.base_url and provider.api_key_env):
        raise ConfigError(f"{where}: для настоящего провайдера нужны base_url и api_key_env")
    return provider


def _time(value: Any, where: str) -> dt.time:
    try:
        return dt.time.fromisoformat(str(value))
    except ValueError as exc:
        raise ConfigError(f"{where}: время не в формате HH:MM: {value!r}") from exc


def load_config(path: Path | None = None) -> Config:
    path = path or Path(os.environ.get("KP_CONFIG", str(DEFAULT_CONFIG)))
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    lim = _require(raw, "limits", "конфиг")
    limits = Limits(
        per_question_rub=float(_require(lim, "per_question_rub", "limits")),
        per_day_rub=float(_require(lim, "per_day_rub", "limits")),
        per_night_rub=float(_require(lim, "per_night_rub", "limits")),
        night_start_msk=_time(_require(lim, "night_start_msk", "limits"), "limits.night_start_msk"),
        night_end_msk=_time(_require(lim, "night_end_msk", "limits"), "limits.night_end_msk"),
    )
    # разовое переопределение без правки конфига (#10, D-68): KP_LIMIT_PER_QUESTION_RUB, KP_LIMIT_RUN_RUB
    if os.environ.get("KP_LIMIT_PER_QUESTION_RUB"):
        limits = dataclasses.replace(limits, per_question_rub=float(os.environ["KP_LIMIT_PER_QUESTION_RUB"]))
    if os.environ.get("KP_LIMIT_RUN_RUB"):
        limits = dataclasses.replace(limits, per_run_rub=float(os.environ["KP_LIMIT_RUN_RUB"]))
    if not 0 < limits.per_question_rub <= limits.per_day_rub:
        raise ConfigError("limits: лимит на вопрос должен быть > 0 и не больше суточного")
    if limits.per_night_rub > limits.per_day_rub:
        raise ConfigError("limits: лимит на ночь больше суточного")

    fx = _require(_require(raw, "fx", "конфиг"), "usd_rub", "fx")
    providers = {name: _provider(name, body) for name, body in _require(raw, "providers", "конфиг").items()}
    config = Config(
        default_provider=str(_require(raw, "default_provider", "конфиг")),
        limits=limits,
        usd_rub=float(_require(fx, "rate", "fx.usd_rub")),
        usd_rub_as_of=_date(_require(fx, "as_of", "fx.usd_rub"), "fx.usd_rub.as_of"),
        usd_rub_source=_source(_require(fx, "source", "fx.usd_rub"), "fx.usd_rub.source"),
        providers=providers,
    )
    config.provider()  # провайдер по умолчанию обязан быть описан
    return config
