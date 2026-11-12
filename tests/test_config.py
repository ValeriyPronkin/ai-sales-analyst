import re
from pathlib import Path

import pytest

from kp_analyst.config import DEFAULT_CONFIG, ConfigError, load_config


def test_real_config_loads_with_decided_limits() -> None:
    config = load_config()
    # D-14: общие лимиты на обе модели
    assert config.limits.per_question_rub == 5.0
    assert config.limits.per_day_rub == 500.0
    assert config.limits.per_night_rub == 300.0
    assert config.default_provider == "deepseek"


def test_every_real_price_has_date_and_official_source() -> None:
    config = load_config()
    for provider in config.providers.values():
        assert provider.price.as_of is not None
        if provider.kind != "mock":
            assert provider.price.source.startswith("https://"), provider.name
    assert config.usd_rub_source.startswith("https://www.cbr.ru/")


def test_providers_match_decisions() -> None:
    config = load_config()
    deepseek = config.provider("deepseek")
    assert deepseek.model == "deepseek-chat"  # D-14
    assert deepseek.api_key_env == "DEEPSEEK_API_KEY"
    giga = config.provider("gigachat")
    assert giga.api_key_env == "GIGACHAT_CREDENTIALS"
    assert giga.extra is not None
    assert giga.extra["scope"] == "GIGACHAT_API_PERS"
    assert giga.extra["json_schema_mode"] == "system_prompt"
    assert giga.ca_bundle is not None and giga.ca_bundle.name == "russian_trusted_root_ca.pem"


def test_config_has_no_secrets() -> None:
    text = DEFAULT_CONFIG.read_text(encoding="utf-8")
    assert not re.search(r"sk-[A-Za-z0-9]{16,}", text)
    assert not re.search(r"[A-Za-z0-9+/]{60,}={0,2}", text)  # длинный Base64 — похоже на ключ GigaChat


def _broken(tmp_path: Path, old: str, new: str) -> Path:
    text = DEFAULT_CONFIG.read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / "providers.toml"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return path


def test_price_without_date_is_rejected(tmp_path: Path) -> None:
    path = _broken(tmp_path, 'as_of = "2026-10-07"\n', "")
    with pytest.raises(ConfigError, match="as_of"):
        load_config(path)


def test_price_with_non_https_source_is_rejected(tmp_path: Path) -> None:
    path = _broken(tmp_path, '"https://api-docs.deepseek.com/quick_start/pricing"', '"из головы"')
    with pytest.raises(ConfigError, match="источник"):
        load_config(path)


def test_question_limit_above_day_limit_is_rejected(tmp_path: Path) -> None:
    path = _broken(tmp_path, "per_question_rub = 5.0", "per_question_rub = 900.0")
    with pytest.raises(ConfigError, match="лимит"):
        load_config(path)


def test_unknown_default_provider_is_rejected(tmp_path: Path) -> None:
    path = _broken(tmp_path, 'default_provider = "deepseek"', 'default_provider = "nope"')
    with pytest.raises(ConfigError, match="nope"):
        load_config(path)
