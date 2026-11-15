"""I-06: нормализация плана (запятая, тыс. ₽, BOM, версии) и план-факт (D-48). Значения выдуманные (D-11)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import DICTS, make_source
from kp_analyst.agent.loop import PLAN_TOOL
from kp_analyst.etl.build import build
from kp_analyst.etl.normalize import PlanColumns, norm_key
from kp_analyst.etl.plan import read_plan, version_key
from kp_analyst.llm.guard import _check_tool_payload
from kp_analyst.metrics.plan_fact import plan_fact
from kp_analyst.metrics.query import QueryError
from test_agent import make_agent, scripted, text, tool_call

PLAN_DICTS = replace(
    DICTS,
    categories={norm_key("Крупы"): "Крупы", norm_key("Крупа"): "Крупы"},
    plan=PlanColumns(
        roles={
            "month": "месяц",
            "region": "регион",
            "category": "категор",
            "amount": "план",
            "version": "верси",
            "comment": "коммент",
        },
        units={"тыс": 1000.0, "млн": 1_000_000.0},
    ),
)
# Факт фикстуры (conftest): Альфа 2025-01 — 1000, Бета 2025-01 — 500, Альфа 2025-02 — 300, Бета 2025-02 — 200.
PLAN_CSV = (
    "﻿Месяц;Регион;Категория;План, тыс. руб.;Версия;Комментарий\n"
    "01.2025;г. Альфа;Крупы;0,8;v1;\n"
    "01.2025;Бета;Крупа;0,6;v1;\n"
    "02.2025;Альфа;Крупы;0,4;v1;\n"
    "02.2025;Альфа;Крупы;0,25;v2;корректировка\n"
    "02.2025;Бета;Крупы;0,2;v1;\n"
    "03.2025;Альфа;Крупы;1 000,0;v1;\n"
)


@pytest.fixture
def plan_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    src = make_source(tmp_path / "source.db")
    (tmp_path / "plan.csv").write_text(PLAN_CSV, encoding="utf-8")
    (tmp_path / "other.csv").write_text("a;b\n1;2\n", encoding="utf-8")  # не план — пропускается
    out = tmp_path / "clean.db"
    build([src], out, PLAN_DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_read_plan_normalizes(tmp_path: Path) -> None:
    f = tmp_path / "p.csv"
    f.write_text(PLAN_CSV, encoding="utf-8")
    got = read_plan(f, PLAN_DICTS)
    assert got is not None
    rows, problems = got
    assert problems == []
    assert [(r.month, r.region, r.category, r.amount, r.version, r.effective) for r in rows] == [
        ("2025-01", "Альфа", "Крупы", 800.0, "v1", 1),
        ("2025-01", "Бета", "Крупы", 600.0, "v1", 1),
        ("2025-02", "Альфа", "Крупы", 400.0, "v1", 0),
        ("2025-02", "Альфа", "Крупы", 250.0, "v2", 1),
        ("2025-02", "Бета", "Крупы", 200.0, "v1", 1),
        ("2025-03", "Альфа", "Крупы", 1_000_000.0, "v1", 1),  # пробел внутри числа
    ]


def test_plan_units_formats_and_problems(tmp_path: Path) -> None:
    f = tmp_path / "p.csv"
    f.write_text(
        'Месяц,Регион,Категория,План млн\n2025-01,Альфа,Чипсы,"1,5"\nянварь,Альфа,Крупы,1\n2025-02,Гамма,Крупы,x\n',
        encoding="utf-8",
    )
    got = read_plan(f, PLAN_DICTS)
    assert got is not None
    rows, problems = got
    assert [(r.amount, r.category) for r in rows] == [(1_500_000.0, None)]
    assert {(p.cls, p.field, p.value) for p in problems} == {
        ("unknown_value", "plan.category", "Чипсы"),
        ("plan_unparsed", "month", "январь"),
        ("plan_unparsed", "amount", "x"),
    }
    g = tmp_path / "n.csv"
    g.write_text("a;b\n1;2\n", encoding="utf-8")
    assert read_plan(g, PLAN_DICTS) is None


def test_version_order_is_numeric() -> None:
    assert version_key("v10") > version_key("v9") > version_key("v1") > version_key("")


def test_build_stores_plan_and_versions_finding(plan_db: Path) -> None:
    conn = sqlite3.connect(plan_db)
    effective = conn.execute("SELECT month, SUM(amount) FROM plan WHERE effective = 1 GROUP BY 1").fetchall()
    found = conn.execute("SELECT value, period, note FROM dq_findings WHERE class = 'plan_versions'").fetchall()
    conn.close()
    assert effective == [("2025-01", 1400.0), ("2025-02", 450.0), ("2025-03", 1_000_000.0)]
    assert found == [("v1, v2", "2025-02", "v1: 600.00 ₽; v2: 250.00 ₽ (корректировка); действует v2")]


def test_plan_fact_by_region(plan_db: Path) -> None:
    r = plan_fact(month_from="2025-01", month_to="2025-01")
    assert r.outcome == "ok" and (r.plan, r.fact, r.pct) == (1400.0, 1500.0, 107.1)
    assert [(x["region"], x["plan"], x["fact"], x["pct"], x["met"]) for x in r.rows] == [
        ("Бета", 600.0, 500.0, 83.3, False),  # не выполнившие — первыми
        ("Альфа", 800.0, 1000.0, 125.0, True),
    ]
    assert r.versions == []
    conn = sqlite3.connect(plan_db)
    assert conn.execute(r.passport["plan_sql"], r.passport["plan_params"]).fetchall()  # паспорт воспроизводим
    conn.close()


def test_plan_fact_versions_not_summed(plan_db: Path) -> None:
    r = plan_fact(by=None, month_from="2025-02", month_to="2025-02")
    assert (r.plan, r.fact, r.pct) == (450.0, 500.0, 111.1)  # действующая v2 у Альфы + v1 у Беты
    v = {x["version"]: x for x in r.versions}
    assert v["v2"]["effective"] and not v["v1"]["effective"]
    assert (v["v1"]["plan"], v["v1"]["total_plan_if_used"], v["v1"]["pct_if_used"]) == (600.0, 600.0, 83.3)
    assert (v["v2"]["plan"], v["v2"]["total_plan_if_used"], v["v2"]["pct_if_used"]) == (250.0, 450.0, 111.1)
    assert all(x["total_plan_if_used"] != 850.0 for x in r.versions)  # v1 + v2 не складываются
    # комментарий версии — текст заказчика: человеку в паспорте, в LLM — нет (guard его не пропустит)
    assert v["v2"]["comment"] == "корректировка" and "comment" not in json.dumps(r.payload())
    _check_tool_payload({"tool": "plan_fact", **r.payload()})  # guard пропускает (на eval 13.11 O-12 был error)


def test_plan_fact_outcomes(plan_db: Path) -> None:
    no_fact = plan_fact(month_from="2025-03", month_to="2025-03")
    # задание 11, п.2: месяц после конца данных с планом — прогноз по темпу, а не «факта нет»
    assert no_fact.outcome == "forecast" and "2025-03: факта ещё нет" in no_fact.caveats[0]
    no_plan = plan_fact(month_from="2020-01", month_to="2020-12")  # ±3 года тоже без плана
    assert no_plan.outcome == "no_plan" and "план есть за 2025-01..2025-03" in no_plan.caveats[0]
    # П-8: плана за 2024-01 нет — тот же месяц ближайшего года с планом и фактом, допущение от кода
    alt = plan_fact(by=None, month_from="2024-01", month_to="2024-01")
    assert alt.outcome == "ok" and (alt.plan, alt.fact) == (1400.0, 1500.0)
    assert alt.assumption == (
        "За 2024-01 плана нет (план есть за 2025-01..2025-03); считаю тот же период с планом: 2025-01."
    )
    no_region = plan_fact(filters={"region": "Гамма"})
    assert no_region.outcome == "no_entity" and "Альфа" in no_region.caveats[0]
    part = plan_fact(month_from="2025-01", month_to="2025-03")
    assert part.plan_months == ["2025-01", "2025-02"] and any("2025-03" in c for c in part.caveats)
    with pytest.raises(QueryError):
        plan_fact(by="warehouse")


def test_agent_plan_tool(tmp_path: Path, plan_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        plan_db,
        scripted(
            tool_call({"month_from": "2025-01", "month_to": "2025-01"}, name=PLAN_TOOL),
            text("Не выполнила Бета: 83,3 % (500 ₽ из 600 ₽)."),
        ),
    )
    r = agent.ask("Кто в январе 2025 не выполнил план?")
    assert r.status == "ok" and r.unverified == []
    assert r.answer.startswith("Понял как: все регионы, январь 2025, выполнение плана по регионам")
    assert "факт 1 500,00 ₽ из плана 1 400,00 ₽ (107,1 %)" in r.trace[0]
    payload = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert payload["tool"] == PLAN_TOOL and payload["rows"][0]["met"] is False
