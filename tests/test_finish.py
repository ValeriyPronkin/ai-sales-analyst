"""Задание 12: честный отказ без перебора до лимита; «в минусе» — тремя мерками; паспорта сводки без повторов."""

from __future__ import annotations

from pathlib import Path

from test_agent import make_agent, scripted, text, tool_call


def test_not_computed_metric_refused_at_once(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(tmp_path, clean_db, scripted(text("не должно вызываться")))
    r = agent.ask("Где у нас упала цена за единицу?")
    assert r.status == "ok" and mock.calls == []  # без модели и инструментов
    assert "Цену за единицу я пока не считаю" in r.answer and "Могу посчитать" in r.answer
    # если в вопросе есть и считаемое — решает модель; скидку теперь считает инструмент (задание 13, п.2)
    from kp_analyst.agent.loop import not_computed_refusal

    assert not_computed_refusal("Выручка и скидки по Казани") is None
    assert not_computed_refusal("Скидки почти перестали давать?") is None


def test_tool_loop_without_any_result_is_honest_refusal(tmp_path: Path, clean_db: Path) -> None:
    # модель перебирает несуществующий инструмент до лимита шагов
    agent, _ = make_agent(tmp_path, clean_db, scripted(tool_call({}, name="discount_trend")), max_steps=3)
    r = agent.ask("Где выросли бонусы дистрибьюторам?")
    assert r.status == "no_answer"
    assert "Подходящего расчёта для этого вопроса у меня нет" in r.answer and "Не досчитано" not in r.answer


def test_standing_question_gets_three_measures(tmp_path: Path, clean_db: Path) -> None:
    from kp_analyst.agent.loop import STANDING_HINT, standing_question

    assert standing_question("Самара в минусе?") and standing_question("Кто у нас отстаёт?")
    assert not standing_question("Самара в минусе к прошлому году?")  # мерка названа — подсказка не нужна
    assert not standing_question("Почему Самара с лета просела?")  # разбор причины за период — не «в минусе ли»
    agent, mock = make_agent(
        tmp_path, clean_db, scripted(tool_call({"filters": {"region": "Альфа"}}), text("Альфа — 1 300 ₽."))
    )
    agent.ask("Альфа в минусе?")
    assert any(m.get("content") == STANDING_HINT for m in mock.calls[0])


def test_summary_passports_have_no_repeats(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from kp_analyst.etl.build import DEFAULT_SOURCE, build
    from kp_analyst.etl.normalize import load_dictionaries
    from kp_analyst.summary import build as sb

    if not DEFAULT_SOURCE.exists():
        pytest.skip("нет выгрузки task/data/sales.db")
    db = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], db, load_dictionaries())
    monkeypatch.setenv("KP_CLEAN_DB", str(db))
    monkeypatch.setattr(sb, "CACHE_DIR", tmp_path / "cache")
    d = sb.build_summary(None, use_llm=False, db=db)["passports"]
    caveats = d["common"]["caveats"]
    assert len(caveats) == len(set(caveats))  # каждая оговорка — один раз
    formulas = [n["formula"] for n in d["numbers"] if n["formula"]]
    assert d["common"]["formula"] not in formulas and len(formulas) == len(set(formulas))
    assert all(n["value"] and "не число" not in n["value"] and "nan" not in n["value"] for n in d["numbers"])
    assert len({(n["period"], n["value"]) for n in d["numbers"]}) == len(d["numbers"])  # одинаковых строк нет
    plan = d["numbers"][0]
    assert "возвраты" in plan["value"] and "за вычетом" in plan["value"]  # паспорт плана — с суммой возвратов


def test_quality_banner_endpoint(clean_db: Path) -> None:
    from fastapi.testclient import TestClient

    from kp_analyst.app import app

    r = TestClient(app).get("/quality")
    assert r.status_code == 200
    q = r.json()
    assert q["classes"] == len(q["items"]) and all({"label", "rows", "findings"} <= set(x) for x in q["items"])
