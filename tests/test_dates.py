"""I-30 для сводки недели (I-16): период по датам заказа — выручка, возвраты, план к дате, «Понял как», контекст."""

from __future__ import annotations

from pathlib import Path

import pytest

from kp_analyst.agent.loop import clean_context, understood_from, understood_text
from kp_analyst.metrics.plan_fact import plan_fact
from kp_analyst.metrics.query import QueryError, query
from kp_analyst.metrics.returns import returns_breakdown
from test_plan import plan_db  # noqa: F401 — фикстура

# Фикстура (conftest): все продажи — 10-го числа; 2025-01: 1000 + 500, 2025-02: 300 + 200. Возврат R-1 — 2025-01-20.


def test_revenue_by_dates(clean_db: Path) -> None:
    assert query(date_from="2025-01-01", date_to="2025-01-09").total == 0
    r = query(date_from="2025-01-10", date_to="2025-01-16")
    assert r.total == 1500.0
    assert r.passport.period == {
        "month_from": "2025-01",
        "month_to": "2025-01",
        "date_from": "2025-01-10",
        "date_to": "2025-01-16",
    }
    # неделя через границу месяцев — месяцы выводятся из дат
    assert query(date_from="2025-01-27", date_to="2025-02-10").total == 500.0
    # месячный и датированный итог одного месяца совпадают
    assert (
        query(date_from="2025-02-01", date_to="2025-02-28").total
        == query(month_from="2025-02", month_to="2025-02").total
    )


def test_incomplete_period_is_said(clean_db: Path) -> None:
    r = query(date_from="2025-02-09", date_to="2025-02-15")  # данные по 10.02.2025
    assert any("Данные заканчиваются 10.02.2025" in c and "неполный" in c for c in r.passport.caveats)
    assert not any("неполный" in c for c in query(date_from="2025-02-01", date_to="2025-02-10").passport.caveats)


@pytest.mark.parametrize("bad", ["2025-1-10", "2025-02-30", "10.01.2025"])
def test_bad_date_rejected(clean_db: Path, bad: str) -> None:
    with pytest.raises(QueryError, match="ГГГГ-ММ-ДД"):
        query(date_from=bad)


def test_returns_by_return_date(clean_db: Path) -> None:
    assert returns_breakdown(date_from="2025-01-01", date_to="2025-01-19").amount == 0
    r = returns_breakdown(date_from="2025-01-20", date_to="2025-01-26")
    assert r.amount == 50.0 and r.period["date_from"] == "2025-01-20"


def test_plan_to_date_with_forecast(plan_db: Path) -> None:  # noqa: F811
    r = plan_fact(date_to="2025-01-10")
    alfa = next(x for x in r.rows if x["region"] == "Альфа")
    # факт 1–10 января 1000 при плане месяца 800; прогноз — 1000 / 10 дн. × 31 дн.
    assert (alfa["fact"], alfa["plan"], alfa["pct"]) == (1000.0, 800.0, 125.0)
    assert (alfa["days_elapsed"], alfa["days_in_month"], alfa["forecast"]) == (10, 31, 3100.0)
    assert alfa["forecast_pct"] == 387.5 and alfa["on_track"] is True
    assert r.passport["period"]["date_to"] == "2025-01-10" and "Прогноз" in r.passport["formula"]
    assert plan_fact(date_to="2025-01-09").fact == 0


def test_dates_in_understood_and_context() -> None:
    u = understood_from(
        {
            "metric": "revenue",
            "filters": {"region": ["Альфа"]},
            "period": {
                "month_from": "2025-01",
                "month_to": "2025-01",
                "date_from": "2025-01-13",
                "date_to": "2025-01-19",
            },
            "by": [],
        }
    )
    assert "13.01.2025–19.01.2025" in understood_text(u)
    assert clean_context(u) == u  # «Понял как» возвращается контекстом следующего вопроса
