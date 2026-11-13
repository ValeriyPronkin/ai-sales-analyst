"""П-15, П-20 (D-54): относительные периоды — от сегодняшней даты; контекст — только в уточнении."""

from __future__ import annotations

from pathlib import Path

import pytest

from kp_analyst.agent.question import inherits_context, relative_period
from test_agent import make_agent, scripted, text, tool_call

TODAY = "2026-11-13"
COV = ("2024-12", "2026-10")


@pytest.mark.parametrize(
    ("question", "taken", "line"),
    [
        ("Что по итогам прошедшего месяца?", ("2026-10", "2026-10"), None),
        ("а за прошлый месяц?", ("2026-10", "2026-10"), None),
        ("позапрошлый месяц", ("2026-09", "2026-09"), None),
        ("в марте прошлого года", ("2025-03", "2025-03"), None),
        ("прошлый квартал", ("2026-07", "2026-09"), None),
        (
            "выручка в этом месяце",
            ("2026-10", "2026-10"),
            "«в этом месяце» — это 2026-11; в данных его нет, выгрузка до 31.10.2026; считаю последний доступный: "
            "2026-10.",
        ),
        (
            "за этот год",
            ("2026-01", "2026-10"),
            "«этот год» — это 2026-01..2026-11; в данных есть только 2026-01..2026-10, выгрузка до 31.10.2026.",
        ),
    ],
)
def test_relative_period_from_today(question: str, taken: tuple[str, str], line: str | None) -> None:
    p = relative_period(question, TODAY, *COV)
    assert p is not None and (p.month_from, p.month_to) == taken
    assert p.absent_line("2026-10-31") == line
    assert "13.11.2026" in p.hint()


def test_no_relative_phrase() -> None:
    assert relative_period("выручка Самары в марте", TODAY, *COV) is None
    # база сравнения, не период вопроса (eval 13.11, O-06)
    assert relative_period("Как третий квартал к прошлому году по каналам?", TODAY, *COV) is None
    assert relative_period("выручка против прошлого месяца", TODAY, *COV) is None
    assert relative_period("в сравнении с прошлым годом", TODAY, *COV) is None
    from kp_analyst.agent.question import month_without_year

    q3 = month_without_year("Как третий квартал к прошлому году по каналам?", *COV)
    assert q3 is not None and (q3.chosen, q3.others) == ("2026-07..2026-09", ("2025-07..2025-09",))
    p = relative_period("за прошлый месяц к позапрошлому месяцу", TODAY, *COV)
    assert p is not None and p.month_to == "2026-10"


@pytest.mark.parametrize(
    ("question", "inherits"),
    [
        ("Сколько её клиентов ушло и на сколько денег?", True),
        ("Кто самые крупные из ушедших?", True),
        ("А на кого они сейчас записаны?", True),
        ("Ещё какие города этот сбой задел?", True),
        ("А в Казани?", True),
        ("по менеджерам", True),
        ("Возвраты фасованных круп за третий квартал по регионам", False),
        # 08, п.2 (D-65): длинное уточнение с указательными словами о прошлом ответе — наследует
        ("Покажи детализацию по тем клиентам, у которых возвраты больше пяти процентов закупок", True),
        ("Какие товары чаще всего в этих возвратах и у каких менеджеров они оформлены", True),
        ("Разложи такие возвраты по причинам и менеджерам за этот же период подробно", True),
        ("Какая выручка у Казани по каналам за сентябрь 2026 с разбивкой по менеджерам", False),
        ("Сколько мы в Самаре наторговали в марте этого года?", False),
        ("Петрова, средний чек по бакалее к прошлому месяцу", False),
    ],
)
def test_inherits_context(question: str, inherits: bool) -> None:
    assert inherits_context(question) is inherits


def test_full_question_drops_context(tmp_path: Path, clean_db: Path) -> None:
    """П-20: самостоятельный вопрос после вопроса про Альфу — без фильтра Альфы, в модель контекст не уходит."""
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    ctx = {"metric": "revenue", "filters": {"region": ["Альфа"]}, "month_from": "2025-01", "month_to": "2025-01"}
    r = agent.ask("Какая выручка по всем регионам за весь период данных?", context=ctx)
    assert r.status == "ok" and not any("Контекст прошлого" in m["content"] for m in mock.calls[0] if m.get("content"))
    assert r.answer.startswith("Понял как: все регионы")


def test_relative_period_retry_when_wrong_month(
    tmp_path: Path, clean_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """П-15: модель посчитала не тот месяц → повтор с периодом от сегодняшней даты; первая строка — от кода."""
    import kp_analyst.agent.loop as loop_mod

    monkeypatch.setenv("KP_TODAY", "2025-03-05")
    monkeypatch.setattr(loop_mod, "data_coverage", lambda: ("2025-01", "2025-02"))
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(
            tool_call({"month_from": "2025-01", "month_to": "2025-01"}),
            text("За 2025-01 — 1 500 ₽."),
            tool_call({"month_from": "2025-02", "month_to": "2025-02"}),
            text("За 2025-02 — 500 ₽."),
        ),
    )
    r = agent.ask("Сколько продали по итогам прошлого месяца?")
    assert "2025-02" in mock.calls[2][-1]["content"]  # повтор с нужным периодом
    assert r.status == "ok" and "февраль 2025" in r.answer.splitlines()[0]


def test_long_followup_with_reference_keeps_period(tmp_path: Path, clean_db: Path) -> None:
    """08, п.2 (D-65): «Покажи детализацию по тем клиентам, у которых …» после вопроса за 2025-02 — контекст
    (и период) уходит в модель; самостоятельный длинный вопрос без отсылок — нет."""
    ctx = {"metric": "returns", "filters": {}, "month_from": "2025-02", "month_to": "2025-02", "by": ["region"]}
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    agent.ask("Покажи детализацию по тем клиентам, у которых возвраты больше пяти процентов закупок", context=ctx)
    assert any(
        "Контекст прошлого" in str(m.get("content")) and "2025-02" in str(m.get("content")) for m in mock.calls[0]
    )
    agent2, mock2 = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    agent2.ask("Какая выручка у Альфы по клиентам за весь период с разбивкой по месяцам", context=ctx)
    assert not any("Контекст прошлого" in str(m.get("content")) for m in mock2.calls[0])
