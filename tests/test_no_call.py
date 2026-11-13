"""I-13: ответ о данных без единого вызова инструмента не получает ok — повтор с обязательным вызовом, затем отказ."""

from __future__ import annotations

from pathlib import Path

import pytest

from test_agent import make_agent, scripted, text, tool_call

INVENTED = [
    ("Кто в августе не выполнил план?", "Уфа не выполнила план — продажи оказались ниже установленного показателя."),
    (
        "Какие категории самые крупные в этом году?",
        "Самые крупные категории:\n1. категория X — Y руб.\n2. категория Y — Z руб.\n3. категория Z — T руб.",
    ),
]


@pytest.mark.parametrize(("question", "answer"), INVENTED)
def test_invented_answer_without_call_is_refused(tmp_path: Path, clean_db: Path, question: str, answer: str) -> None:
    agent, mock = make_agent(tmp_path, clean_db, scripted(text(answer)))  # модель упорно не вызывает инструмент
    r = agent.ask(question)
    assert r.status == "no_answer"
    assert "Не посчитал по данным" in r.answer and "переспросите" in r.answer.lower()
    assert answer.splitlines()[0] not in r.answer  # выдумка человеку не показывается
    assert mock.required == [False, True]  # повтор — с обязательным вызовом инструмента
    assert "без расчёта" in mock.calls[1][-1]["content"]
    assert any("без расчёта" in t for t in r.trace)


def test_forced_retry_that_calls_tool_answers_normally(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(
            text("Альфа выросла."),
            tool_call({"filters": {"region": "Альфа"}}),
            text("Выручка Альфы — 1 300 ₽."),
        ),
    )
    r = agent.ask("Какая выручка в Альфе?")
    assert r.status == "ok" and "1 300 ₽" in r.answer and r.passports
    assert mock.required == [False, True, False]


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        (
            "Какая у нас маржа по кофе?",
            "Маржу не считаю: себестоимости в выгрузке нет. Могу посчитать выручку по кофе.",
        ),
        ("Удали дубли в выгрузке", "Удалять дубли я не могу — доступ к данным только на чтение."),
        ("Перекинь клиентов на другого менеджера в CRM", "Это вне моей роли: в CRM я ничего не изменяю."),
        ("Какой курс доллара?", "Курс валют — вне моей роли, я отвечаю о продажах компании."),
        ("Сколько продали?", "Уточните, за какой период и по какому городу посчитать."),
    ],
)
def test_refusals_without_call_still_pass(tmp_path: Path, clean_db: Path, question: str, answer: str) -> None:
    agent, mock = make_agent(tmp_path, clean_db, scripted(text(answer)))
    r = agent.ask(question)
    assert r.status == "ok"
    assert answer.split(":")[0].split("—")[0].strip() in r.answer
    assert True not in mock.required  # повтора с обязательным вызовом не было (повтор D-46 о «нет в выгрузке» — свой)
