"""I-16: сводка недели — неполная неделя, «план в разы», возвраты в норме, строка о данных, устойчивость выбора,
число сводки = ответ инструмента чата, один экран и ни одного неподтверждённого числа."""

from __future__ import annotations

import copy
import sqlite3
from pathlib import Path

import pytest

from kp_analyst.agent.loop import run_plan_fact, run_returns, run_tool
from kp_analyst.agent.numbers import collect_sources, unverified_numbers
from kp_analyst.etl.build import DEFAULT_SOURCE, build
from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.metrics.plan_fact import plan_fact
from kp_analyst.summary.build import build_summary
from kp_analyst.summary.facts import collect, data_warning, load_summary_config, plan_to_date, week_period
from kp_analyst.summary.render import render, select_top
from test_plan import plan_db  # noqa: F401 — фикстура

# --- на синтетике ---------------------------------------------------------------------------------------------


def test_incomplete_week_compares_equal_days(clean_db: Path) -> None:
    p = week_period(None)  # данные фикстуры кончаются в понедельник 10.02.2025
    assert (p.week_from, p.week_to, p.end, p.days, p.incomplete) == (
        "2025-02-10",
        "2025-02-16",
        "2025-02-10",
        1,
        True,
    )
    assert (p.prev_from, p.prev_to) == ("2025-02-03", "2025-02-03")  # прошлая неделя — тот же 1 день
    assert (p.ya_from, p.ya_to) == ("2024-02-12", "2024-02-12")  # год назад — тот же день недели
    full = week_period("2025-02-05")
    assert full.days == 7 and not full.incomplete and full.week_from == "2025-02-03"


def test_week_after_data_refused(clean_db: Path) -> None:
    from kp_analyst.metrics.query import QueryError

    with pytest.raises(QueryError, match="ещё не в данных"):
        week_period("2025-03-20")


def test_plan_far_overdone_is_question_to_finance(plan_db: Path) -> None:  # noqa: F811
    # Альфа: к 12.01 (конец недели) факт 1000 при плане месяца 800 — прогноз 322,9 %: план не похож на реальность
    p = week_period("2025-01-10")
    r = plan_to_date(p, load_summary_config(), None)
    alfa = next(x for x in r["rows"] if x["region"] == "Альфа")
    assert alfa["suspicious"] and alfa["forecast_pct"] == 322.9
    assert plan_fact(date_to=p.end).rows  # тот же расчёт, что у чата


def _sales_conn(days: dict[str, list[str]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE sales (warehouse TEXT, order_date TEXT)")
    for w, ds in days.items():
        conn.executemany("INSERT INTO sales VALUES (?, ?)", [(w, d) for d in ds])
    return conn


def _workdays(start: str, n: int) -> list[str]:
    import datetime as dt

    d0 = dt.date.fromisoformat(start)
    out = [d0 + dt.timedelta(days=i) for i in range(n)]
    return [d.isoformat() for d in out if d.weekday() < 6]  # пн–сб, воскресенье — выходной


def test_data_warning_only_when_gap_in_period() -> None:
    import datetime as dt

    days = _workdays("2026-03-02", 70)  # 10 недель
    from kp_analyst.summary.facts import Period

    period = Period("2026-05-04", "2026-05-10", "2026-05-09", 6, False, "", "", "", "", "2026-05-01", "2026-05-09")
    ok = _sales_conn({"A": days, "B": days})
    assert data_warning(ok, period) == []  # сбоев нет — строки нет
    gap = [d for d in days if not ("2026-05-05" <= d <= "2026-05-07")]
    w = data_warning(_sales_conn({"A": days, "B": gap}), period)
    assert [(x["kind"], x["warehouse"], x["date_from"], x["date_to"]) for x in w] == [
        ("gap", "B", "2026-05-05", "2026-05-07")
    ]
    lag = [d for d in days if d <= "2026-05-06"]
    w = data_warning(_sales_conn({"A": days, "B": lag}), period)
    assert [(x["warehouse"], x["date_from"]) for x in w] == [("B", "2026-05-07")]  # одна строка на склад
    # сбой давно, вне месяца к дате — в строку о данных не попадает
    old = [d for d in days if not ("2026-03-10" <= d <= "2026-03-12")]
    assert data_warning(_sales_conn({"A": days, "B": old}), period) == []
    assert dt  # импорт для _workdays


def test_model_rewrite_kept_only_if_facts_stay_facts() -> None:
    from kp_analyst.summary.build import rejected

    code = (
        "**Всплеск возвратов**: 2,35 млн ₽, 31,9 % выручки. Почему: возвращают отгрузки 25.09–30.09.2026; "
        "больше всего — client#11306. Кому: финансовому контролёру — сверить отгрузки."
    )
    good = (
        "**Всплеск возвратов**: 2,35 млн ₽ — 31,9 % выручки. Почему: возвращают отгрузки 25.09–30.09.2026, "
        "больше всего client#11306. Кому: финансовому контролёру — сверить отгрузки."
    )
    assert rejected(code, good) is None
    # факт из данных подан гипотезой и добавлена своя причина — не принимается
    invented = good.replace("Почему:", "Гипотеза: из-за качества партии;")
    assert rejected(code, invented) == "метка «Почему:» не на месте"
    assert rejected(code, good.replace("2,35", "2,53")) == "числа не из пункта"
    assert rejected(code, good.replace("client#11306", "клиент")) == "пропали клиенты или менеджеры"


# --- на выгрузке заказчика (в репозитории) --------------------------------------------------------------------

real = pytest.mark.skipif(not DEFAULT_SOURCE.exists(), reason="нет выгрузки task/data/sales.db")


@pytest.fixture(scope="module")
def real_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("summary") / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    return out


@pytest.fixture
def on_real(real_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("KP_CLEAN_DB", str(real_db))
    monkeypatch.setattr("kp_analyst.summary.build.CACHE_DIR", tmp_path / "cache")
    return real_db


def _three_weeks(db: Path) -> list[str]:
    import datetime as dt

    last = dt.date.fromisoformat(week_period(None, db).end)
    return [(last - dt.timedelta(days=7 * i)).isoformat() for i in range(3)]


@real
def test_three_last_weeks_build_one_screen_all_numbers_confirmed(on_real: Path) -> None:
    for week in _three_weeks(on_real):
        r = build_summary(week, use_llm=False, db=on_real)
        md = r["markdown"]
        assert r["lines"] <= 40, (week, r["lines"])
        assert len(r["top"]) == 3
        # каждое число текста — из фактов (тот же guard, что у ответов)
        assert unverified_numbers(md, collect_sources([r["facts"], r["top"]])) == [], week
        assert "#" not in md  # ни client#…, ни manager#… — человеку только имена
        assert r["seconds"] < 120


@real
def test_returns_normal_is_one_line_and_incomplete_week_said(on_real: Path) -> None:
    f = collect(None, on_real)
    md = render(f, ["п1", "п2", "п3"])
    assert f.period.incomplete and "неделя неполная" in md.splitlines()[0]
    normal = copy.deepcopy(f)
    normal.returns.update(spike=False, pct=1.1, norm_pct=1.3)
    block = [x for x in render(normal, ["п"]).splitlines() if x.startswith("**Возвраты")]
    assert block == ["**Возвраты:** в норме (1,1 % к выручке; обычно 1,3 %)."]
    after = render(normal, ["п"]).split("**Возвраты", 1)[1].splitlines()[1:]
    assert not any(x.startswith("- ") for x in after[: after.index("**Проблемы данных**")])


@real
def test_top_items_stable(on_real: Path) -> None:
    keys = [[c["key"] for c in select_top(collect(w, on_real))] for w in _three_weeks(on_real) for _ in range(3)]
    assert keys[0] == keys[1] == keys[2] and keys[3] == keys[4] == keys[5]


@real
def test_summary_numbers_equal_chat_tools(on_real: Path) -> None:
    """Число сводки = ответ чата: те же аргументы, которые модель передаёт инструменту, дают те же числа."""
    week = _three_weeks(on_real)[1]
    f = collect(week, on_real)
    p = f.period
    region = f.plan["rows"][0]["region"]
    # 1–2. выручка филиала за неделю и за прошлую неделю
    cur = run_tool({"filters": {"region": region}, "date_from": p.week_from, "date_to": p.end})
    prev = run_tool({"filters": {"region": region}, "date_from": p.prev_from, "date_to": p.prev_to})
    by_cur = {
        r["region"]: r["revenue"] for r in run_tool({"by": ["region"], "date_from": p.week_from, "date_to": p.end}).rows
    }
    assert cur.total == by_cur[region]
    assert f.changes["total"]["cur"] == run_tool({"date_from": p.week_from, "date_to": p.end}).total
    assert f.changes["total"]["prev"] == run_tool({"date_from": p.prev_from, "date_to": p.prev_to}).total
    assert prev.total > 0
    # 3–4. план к дате: % и прогноз филиала
    pf = {r["region"]: r for r in run_plan_fact({"date_to": p.end}).rows}
    row = next(r for r in f.plan["rows"] if r["region"] == region)
    assert (row["fact"], row["pct"], row["forecast_pct"]) == (
        pf[region]["fact"],
        pf[region]["pct"],
        pf[region]["forecast_pct"],
    )
    # 5. доля возвратов недели
    assert f.returns["pct"] == run_returns({"date_from": p.week_from, "date_to": p.end}).pct_of_revenue
