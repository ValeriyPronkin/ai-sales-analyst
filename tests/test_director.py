"""Задание 11 (набор «директор»): классы провалов — по тесту на класс."""

from __future__ import annotations

from pathlib import Path

from kp_analyst.metrics.query import query
from test_plan import plan_db  # noqa: F401 — фикстура

# Фикстура (conftest): клиент 1 — 1000 + 300, клиент 2 — 500 + 200 (выручка 2000 за весь период).


def test_concentration_counts_all_groups(clean_db: Path) -> None:
    r = query(by=["client"], limit=1)  # показана одна группа, концентрация — по всем
    c = r.concentration
    assert c is not None
    assert (c["groups"], c["top1_share_pct"], c["groups_for_50_pct"], c["groups_for_80_pct"]) == (2, 65.0, 1, 2)
    assert query(by=["month"]).concentration is None  # для месяцев не имеет смысла


def test_future_month_with_plan_is_forecast(plan_db: Path) -> None:  # noqa: F811
    from kp_analyst.metrics.plan_fact import plan_fact

    # данные фикстуры — по 10.02.2025, план есть и на 03.2025 (Альфа 1 000 000)
    r = plan_fact(month_from="2025-03", month_to="2025-03")
    assert r.outcome == "forecast"
    alfa = next(x for x in r.rows if x["region"] == "Альфа")
    # темп последних 28 дней (14.01–10.02): у Альфы 300 → прогноз 300 / 28 × 31
    assert (alfa["plan"], alfa["pace_28d"], alfa["forecast"]) == (1_000_000.0, 300.0, 332.14)
    assert alfa["on_track"] is False and alfa["ya_fact"] == 0.0
    assert r.assumption and r.assumption.startswith("2025-03: факта ещё нет (данные по 10.02.2025); план")


def test_future_plan_question_detected(plan_db: Path) -> None:  # noqa: F811
    from kp_analyst.agent.loop import future_plan_month
    from kp_analyst.agent.question import month_from_context

    a = month_from_context("Март выполним по плану?", None, "2024-03", "2025-02")
    assert future_plan_month("Март выполним по плану?", a) == "2025-03"
    b = month_from_context("Какая выручка в марте?", None, "2024-03", "2025-02")
    assert future_plan_month("Какая выручка в марте?", b) is None  # не о плане — прежнее допущение о годе


def test_open_question_answered_with_summary_not_clarify(tmp_path: Path, clean_db: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from kp_analyst.summary import build as sb
    from test_agent import make_agent, scripted, text

    monkeypatch.setattr(sb, "CACHE_DIR", tmp_path / "cache")
    agent, mock = make_agent(tmp_path, clean_db, scripted(text("Уточните, что важнее.")))
    r = agent.ask("Есть что-то, что мне важно знать, а я не спросил?")
    assert r.status == "ok" and "**Главное**" in r.answer and "Сводка недели" in r.answer
    assert "Уточните" not in r.answer and mock.calls == []  # без модели, пункты выбирает код
    odd = agent.ask("Что странного в цифрах?")
    assert "**Проблемы данных**" in odd.answer


def test_week_to_week_compare_by_days(clean_db: Path) -> None:
    import pytest

    from kp_analyst.metrics.compare import compare
    from kp_analyst.metrics.query import QueryError

    r = compare(by="client", a_from="2025-01-06", a_to="2025-01-12", b_from="2025-02-10", b_to="2025-02-16")
    assert (r.a.total, r.b.total) == (1500.0, 500.0) and r.passport["by_days"] is True
    assert all(x["status"] in ("", "нет покупок во втором периоде", "не покупал в первом периоде") for x in r.rows)
    with pytest.raises(QueryError, match="одной длины"):
        compare(by="client", a_from="2025-01-06", a_to="2025-01-12", b_from="2025-02-03", b_to="2025-02-05")


def test_today_is_one_date_for_conversation(clean_db: Path) -> None:
    from kp_analyst.agent.loop import data_today

    line = data_today()  # данные фикстуры — по понедельнику 10.02.2025
    assert "Последний день данных — 10.02.2025" in line and "date_to=2025-02-10" in line
    assert "10.02.2025–10.02.2025 (1 дн. из 7, неполная)" in line and "03.02.2025–03.02.2025" in line


def test_products_are_a_dimension(clean_db: Path) -> None:
    r = query(by=["product"])
    assert r.rows and all("product" in x for x in r.rows)  # товары в выгрузке есть — разбивка по ним работает


def test_completeness_finds_missing_days(clean_db: Path) -> None:
    from kp_analyst.metrics.completeness import completeness

    r = completeness(filters={"warehouse": "WX"}, date_from="2025-01-10", date_to="2025-01-10")
    assert r.complete and r.warehouses[0]["days_with_data"] == 1


def test_new_clients_for_month(clean_db: Path) -> None:
    from kp_analyst.metrics.clients import count_clients

    r = count_clients(month_from="2025-01", month_to="2025-01")
    assert r.new is not None and r.new["first_purchase"] == 2  # оба клиента фикстуры впервые купили в январе
    assert count_clients(month_from="2025-02", month_to="2025-02").new["first_purchase"] == 0  # type: ignore[index]


def test_returns_to_prior_shipments_named_in_chat_numbers(plan_db: Path) -> None:  # noqa: F811
    from kp_analyst.metrics.returns import returns_breakdown

    # возврат R-2 (30 ₽, 05.02) — к январской отгрузке Альфы: 6 % февральской выручки (500) — выше порога 5 %
    notes = [c for c in returns_breakdown(month_from="2025-02", month_to="2025-02").caveats if "другого периода" in c]
    assert notes and "к отгрузкам 2025-01" in notes[0]
    assert any("к отгрузкам 2025-01" in c for c in query(month_from="2025-02", month_to="2025-02").passport.caveats)


def test_completeness_weekend_is_not_a_gap_real_gap_found(tmp_path: Path) -> None:
    import pytest

    from kp_analyst.etl.build import DEFAULT_SOURCE, build
    from kp_analyst.etl.normalize import load_dictionaries
    from kp_analyst.metrics.completeness import completeness

    if not DEFAULT_SOURCE.exists():
        pytest.skip("нет выгрузки task/data/sales.db")
    db = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], db, load_dictionaries())
    # февраль 2026: воскресенья без строк у складов — выходные, не пропуски (в eval модель приняла их за сбой)
    feb = completeness(date_from="2026-02-01", date_to="2026-02-28", db=db)
    assert feb.complete and all(not w["missing_days"] for w in feb.warehouses)
    # пропуск выгрузки склада W03 в начале августа 2025 (O-13) — находится
    aug = completeness(filters={"warehouse": "W03"}, date_from="2025-08-04", date_to="2025-08-10", db=db)
    assert not aug.complete and len(aug.warehouses[0]["missing_days"]) == 6
