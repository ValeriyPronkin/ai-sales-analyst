"""Приёмка сводки (kb/inbox/10): план за вычетом возвратов, план периода отгрузки под вопросом, действие из
известной причины, код вне справочника — в проблемах данных, резкое падение — сначала проверка выгрузки."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from kp_analyst.agent.loop import run_plan_fact
from kp_analyst.etl.build import DEFAULT_SOURCE, build
from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.metrics.plan_fact import plan_fact
from kp_analyst.summary.facts import collect
from kp_analyst.summary.render import known_cause_action, reason_text, render, select_top
from test_plan import plan_db  # noqa: F401 — фикстура

# --- синтетика: возвраты в план-факте --------------------------------------------------------------------------
# Фикстура (conftest): Бета, январь — отгружено 500, возврат R-1 50 (20.01, заказ января);
# Альфа — заказ января на 1000, его возврат R-2 30 пришёл 05.02 (к отгрузке прошлого месяца).


def test_plan_fact_net_of_returns(plan_db: Path) -> None:  # noqa: F811
    jan = {r["region"]: r for r in plan_fact(month_from="2025-01", month_to="2025-01").rows}
    beta = jan["Бета"]
    assert (beta["fact"], beta["returns"], beta["fact_net"], beta["pct"], beta["pct_net"]) == (
        500.0,
        50.0,
        450.0,
        83.3,
        75.0,
    )
    # возврат Альфы (30) пришёл в феврале к январской отгрузке; 3 % отгрузок — ниже порога 5 %: поле «без
    # вернувшихся отгрузок» модели не отдаётся (его путали с «по отгрузкам», задание 11)
    alfa = jan["Альфа"]
    assert alfa["returns"] == 0.0 and "pct_net_shipments" not in alfa
    feb = {r["region"]: r for r in plan_fact(month_from="2025-02", month_to="2025-02").rows}
    assert (feb["Альфа"]["returns"], feb["Альфа"]["returns_prior"]) == (30.0, 30.0)
    assert (feb["Альфа"]["prior_from"], feb["Альфа"]["prior_to"]) == ("2025-01", "2025-01")


def test_met_is_net_of_returns(plan_db: Path) -> None:  # noqa: F811
    r = plan_fact(month_from="2025-01", month_to="2025-01")
    assert r.pct_net is not None and r.fact_net == r.fact - r.returns
    assert all(x["met"] == (x["fact_net"] >= x["plan"]) for x in r.rows)


def test_known_cause_gives_action_unknown_does_not() -> None:
    info = {"code": "R9", "label": "возврат по договорённости", "first_date": "2026-10-05", "new": True}
    assert "кто и на каких условиях согласовал «возврат по договорённости»" in str(known_cause_action(info))
    assert known_cause_action({"code": "R9", "label": None}) is None
    assert reason_text(info) == "R9 «возврат по договорённости» — новый код, впервые 05.10.2026"


# --- выгрузка заказчика ----------------------------------------------------------------------------------------

real = pytest.mark.skipif(not DEFAULT_SOURCE.exists(), reason="нет выгрузки task/data/sales.db")


@pytest.fixture(scope="module")
def real_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("review") / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    return out


@pytest.fixture
def on_real(real_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KP_CLEAN_DB", str(real_db))
    return real_db


def _plan_lines(md: str) -> list[str]:
    return [x for x in md.splitlines() if x.startswith("| ") and "Филиал" not in x and "Всего" not in x]


@real
def test_no_plain_met_when_returns_big(on_real: Path) -> None:
    f = collect(None, on_real)
    for line, r in zip(_plan_lines(render(f, ["п"])), f.plan["rows"], strict=True):
        if r["returns_big"]:
            assert "возвраты" in line, line  # «выполнен» без оговорки о возвратах — нельзя
    # искусственно: выполнен по отгрузкам и за вычетом, но возвраты большие — всё равно с оговоркой
    g = copy.deepcopy(f)
    row = g.plan["rows"][0]
    row.update(met=True, met_shipped=True, returns_big=True, returns_pct_of_fact=12.0)
    row.pop("prior_check", None)
    line = _plan_lines(render(g, ["п"]))[0]
    assert "выполнен, но возвраты — 12,0 % отгрузок" in line


@real
def test_returns_to_prior_shipments_make_main_item_about_that_plan(on_real: Path) -> None:
    f = collect(None, on_real)
    flagged = [r for r in f.plan["rows"] if r.get("prior_check")]
    assert flagged, "в данных есть возвраты октября к отгрузкам сентября"
    top = select_top(f)
    item = next(c for c in top if c["kind"] == "plan_returns")
    region = item["key"].split(":", 1)[1]
    assert item["what"].startswith(f"{region} — под вопросом выполнение плана")
    assert "по отгрузкам" in item["how_much"] and "без вернувшихся" in item["how_much"]
    assert "кто и на каких условиях" in item["do"]  # причина в данных — действие из неё, не «выяснить причину»
    # та же история не дублируется пунктом «клиенты сократили закупки» по тем же клиентам
    assert not any(c["kind"] == "client_drop" and c["entities"] & item["entities"] for c in top if c is not item)


@real
def test_code_outside_directory_not_in_managers(on_real: Path) -> None:
    import datetime as dt

    last = dt.date.fromisoformat(collect(None, on_real).period.end)
    for i in range(3):
        f = collect((last - dt.timedelta(days=7 * i)).isoformat(), on_real)
        assert all(m["in_directory"] for m in f.managers["rows"])
        md = render(f, ["п"])
        block = md.split("**Менеджеры**", 1)[1].split("\n\n", 1)[0] if "**Менеджеры**" in md else ""
        assert "нет в справочнике" not in block


@real
def test_sharp_branch_drop_checks_export_first(on_real: Path) -> None:
    f = collect(None, on_real)
    checked = [r for r in f.changes["rows"] if r.get("check")]
    assert checked
    for r in checked:
        c = r["check"]
        assert c["warehouses"] and c["region_days"]["cur"] == c["region_days"]["prev"] == c["days"]
        assert c["load_ok"]  # все дни загружены, у соседей по складу строк не меньше — это не сбой выгрузки


@real
@pytest.mark.parametrize(
    ("period", "key"),
    [
        ({"month_from": "2026-10", "month_to": "2026-10"}, "now"),
        ({"month_from": "2026-09", "month_to": "2026-09"}, "prior"),
        ({"month_from": "2026-07", "month_to": "2026-09"}, "q3"),
    ],
)
def test_plan_numbers_same_in_chat(on_real: Path, period: dict[str, str], key: str) -> None:
    """Число сводки = ответ чата: план филиала с возвратами за октябрь, сентябрь (период отгрузки) и Q3."""
    f = collect(None, on_real)
    row = next(r for r in f.plan["rows"] if r.get("prior_check"))
    region = row["region"]
    chat = next(r for r in run_plan_fact({**period, "filters": {"region": region}}).rows if r["region"] == region)
    if key == "now":
        assert (chat["fact"], chat["returns"], chat["pct"], chat["pct_net"]) == (
            row["fact"],
            row["returns"],
            row["pct"],
            row["pct_net"],
        )
    elif key == "prior":
        pc = row["prior_check"]
        assert (chat["pct"], chat["pct_net_shipments"], chat["returns_of_shipments"]) == (
            pc["pct"],
            pc["pct_net_shipments"],
            pc["returns_of_shipments"],
        )
    else:
        assert chat["pct_net_shipments"] < chat["pct"]  # Q3 без вернувшихся отгрузок — ниже, чем по отгрузкам
