"""Задание 15 (последние мелочи перед боевым дублем): по тесту на пункт."""

from __future__ import annotations

from pathlib import Path


def test_city_scope_rules() -> None:
    from kp_analyst.agent.loop import city_scope

    words = {"альфа", "альфы", "бета", "беты"}
    assert city_scope("Какая средняя скидка в марте?", "Альфа", words) == "Альфа"
    assert city_scope("Какая скидка у Беты?", "Альфа", words) is None  # назван другой город
    assert city_scope("Скидка по регионам за март", "Альфа", words) is None
    assert city_scope("Сравни все филиалы по выручке", "Альфа", words) is None
    assert city_scope("Выручка компании за год", "Альфа", words) is None
    assert city_scope("Мои клиенты по регионам", "Альфа", words) == "Альфа"  # «мои» — всегда свой город
    assert city_scope("Какая средняя скидка?", None, words) is None


def test_city_goes_into_discount_filter(tmp_path: Path, clean_db: Path) -> None:
    from kp_analyst.agent.loop import CITY_HINT, DISCOUNT_TOOL
    from test_agent import make_agent, scripted, text, tool_call

    agent, mock = make_agent(
        tmp_path, clean_db, scripted(tool_call({"by": "category"}, name=DISCOUNT_TOOL), text("Скидка посчитана."))
    )
    r = agent.ask("Какая у нас средняя скидка?", city="Альфа")
    assert any(m.get("content") == CITY_HINT.format(city="Альфа") for m in mock.calls[0])
    assert "Альфа" in r.trace[0] and "все регионы" not in r.trace[0]


def test_city_not_forced_when_other_region_named(tmp_path: Path, clean_db: Path) -> None:
    from kp_analyst.agent.loop import DISCOUNT_TOOL
    from test_agent import make_agent, scripted, text, tool_call

    agent, _ = make_agent(
        tmp_path,
        clean_db,
        scripted(tool_call({"filters": {"region": "Бета"}}, name=DISCOUNT_TOOL), text("Скидка посчитана.")),
    )
    r = agent.ask("Какая средняя скидка у Беты?", city="Альфа")
    assert "Бета" in r.trace[0] and "Альфа" not in r.trace[0]
    agent2, _ = make_agent(
        tmp_path, clean_db, scripted(tool_call({"by": "region"}, name=DISCOUNT_TOOL), text("Скидка посчитана."))
    )
    r2 = agent2.ask("Какая средняя скидка?", city="Альфа")  # разбивка по регионам — без среза
    assert "все регионы" in r2.trace[0]


def test_per_month_label_on_multi_month_totals() -> None:
    from kp_analyst.agent.loop import per_month_mislabel

    # сравнение категорий год к году двумя запросами выручки за 10 месяцев: «в месяц» у сумм — ошибка
    a = {
        "total": 259_800_000.0,
        "by": ["category"],
        "period": {"month_from": "2025-01", "month_to": "2025-10"},
        "rows": [{"category": "Напитки", "revenue": 23_800_000.0}],
    }
    b = {
        "total": 318_600_000.0,
        "by": ["category"],
        "period": {"month_from": "2026-01", "month_to": "2026-10"},
        "rows": [{"category": "Напитки", "revenue": 30_600_000.0}],
    }
    assert per_month_mislabel("Напитки: 23,8 → 30,6 млн ₽ в месяц.", [a, b]) == "30,6 млн"
    assert per_month_mislabel("Итог: 259,8 → 318,6 млн ₽ в месяц.", [a, b]) == "318,6 млн"
    assert per_month_mislabel("Напитки: 23,8 → 30,6 млн ₽ за 10 месяцев.", [a, b]) is None
    # выручка одного месяца — «в месяц» верно
    m = {"total": 7_360_000.0, "by": [], "period": {"month_from": "2026-02", "month_to": "2026-02"}, "rows": []}
    assert per_month_mislabel("Казань: 7,36 млн ₽ в месяц.", [m]) is None
    # разбивка по месяцам — значения месячные
    bm = {**a, "by": ["month"], "rows": [{"month": "2025-01", "revenue": 23_800_000.0}]}
    assert per_month_mislabel("Январь: 23,8 млн ₽ в месяц.", [bm]) is None


def test_day_range_before_date_is_date() -> None:
    from kp_analyst.agent.numbers import unverified_numbers

    for t in ("Неделя с 22 по 31.10 — 5 400 ₽.", "С 22 до 31.10: 5 400 ₽.", "с 22 по 31 октября — 5 400 ₽."):
        assert unverified_numbers(t, [5400.0]) == [], t
    assert [n.raw for n in unverified_numbers("Выручка 22 по региону, 31.10.", [])] == ["22"]  # не диапазон


def test_season_only_with_number() -> None:
    from kp_analyst.agent.loop import season_with_number

    sea = {"seasonal": {"change_pct_per_month": -4.6, "now_change_pct_per_month": -28.6}}
    ans = "Самара просела на 28,6 %. Часть спада сезонная. Главное — ушли клиенты Выдумкиной."
    out = season_with_number(ans, [sea])
    assert "Часть спада сезонная" not in out and "ушли клиенты" in out
    assert "−4,6 % в месяц, сейчас −28,6 %" in out and "только эта часть" in out
    # с числом — оставляем как есть
    ok = "Сезонно летом обычно около −5 %, остальное — уход клиентов."
    assert season_with_number(ok, [sea]) == ok
    # без базы сезонности в расчёте — голое «сезонно» просто вырезается
    assert season_with_number("Спад сезонный. Ушли клиенты.", []) == "Ушли клиенты."


def test_season_opposite_direction_not_explained() -> None:
    from kp_analyst.agent.loop import season_with_number

    # год назад тот же переход давал рост — сезон спад не объясняет вовсе (кадр 3 видео, когорта)
    sea = {"seasonal": {"change_pct_per_month": 9.6, "now_change_pct_per_month": -78.4}}
    out = season_with_number("Ушли клиенты. Отчасти это сезон.", [sea])
    assert "+9,6 % в месяц, сейчас −78,4 % — сезон этот спад не объясняет." in out
    assert "только эта часть" not in out
