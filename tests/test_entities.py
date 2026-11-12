"""I-14 часть 3 (D-40): похожие названия находит код и молча не подставляет; «нет в данных» — не 0 ₽."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS
from kp_analyst.agent.entities import Index, resolve
from kp_analyst.etl.normalize import Dictionaries, StatusRules, norm_key
from test_agent import make_agent, scripted, text, tool_call

REGIONS = ["Казань", "Самара", "Нижний Новгород", "Великий Новгород", "Набережные Челны", "Уфа"]
CLIENTS = ["ООО «Сеть Уют-5»", "ООО «ТД Уют-5»", "Ресторан «Уют-5»", "ООО «ТД Уют-56»", "Кофейня «Берёзка-14»"]


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> Index:
    db = tmp_path_factory.mktemp("ix") / "clean.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE clients (client_id INTEGER, client_name TEXT, region TEXT)")
    rows = [(i, name, REGIONS[i % len(REGIONS)]) for i, name in enumerate(CLIENTS)]
    rows += [(100 + i, "", r) for i, r in enumerate(REGIONS)]
    conn.executemany("INSERT INTO clients VALUES (?,?,?)", rows)
    conn.commit()
    conn.close()
    dicts = Dictionaries(
        regions={
            norm_key(v): c for c, vs in {"Самара": ["Самара", "Samara"], "Казань": ["Казань"]}.items() for v in vs
        },
        status=StatusRules(frozenset({1}), frozenset(), frozenset(), empty_is_revenue=True),
    )
    return Index.load(db, dicts)


@pytest.mark.parametrize(
    "question",
    [
        "Выручка Казани за март 2026",
        "Что с Казанью?",
        "Выручка Нижнего Новгорода",
        "Продажи в Набережных Челнах",
        "Топ 5 клиентов Самары",
        "Выручка за 5 месяцев",
        "Как там Уфа?",
        "Сама посчитай выручку",
    ],
)
def test_same_name_or_case_is_not_an_assumption(index: Index, question: str) -> None:
    r = resolve(question, index)
    assert (r.question, r.assumptions, r.clarify) == (question, [], None)


@pytest.mark.parametrize(
    ("question", "raw", "canon"),
    [
        ("Выручка Казан за март 2026", "Казан", "Казань"),  # опечатка
        ("Сколько продала Samara?", "Samara", "Самара"),  # латиница из словаря
        ("Сколько продала Kazan?", "Kazan", "Казань"),  # латиница не из словаря — транслитерация
        ("Выручка в НН", "НН", "Нижний Новгород"),  # сокращение
        ("Как дела в Челнах?", "Челнах", "Набережные Челны"),  # часть названия
        ("Сколько купила Сеть Уют 5?", "Сеть Уют 5", "ООО «Сеть Уют-5»"),  # имя клиента без формы и кавычек
        ("Выручка Берёзка 14", "Берёзка 14", "Кофейня «Берёзка-14»"),
    ],
)
def test_other_spelling_is_replaced_and_said(index: Index, question: str, raw: str, canon: str) -> None:
    r = resolve(question, index)
    assert r.clarify is None and canon in r.question
    assert not re.search(rf"(?<!\w){re.escape(raw)}(?!\w)", r.question)
    assert r.assumptions and r.assumptions[0].startswith(f"«{raw}» — такого") and r.assumptions[0].endswith(f"{canon}.")


@pytest.mark.parametrize(
    ("question", "options"),
    [
        ("Сколько купил Уют 5?", ["ООО «Сеть Уют-5»", "ООО «ТД Уют-5»", "Ресторан «Уют-5»"]),
        ("Выручка в Новгороде", ["Великий Новгород", "Нижний Новгород"]),
    ],
)
def test_several_options_ask_back(index: Index, question: str, options: list[str]) -> None:
    r = resolve(question, index)
    assert r.clarify and all(o in r.clarify for o in options) and "Уточните" in r.clarify
    assert "Уют-56" not in r.clarify  # «5» — не «56»


def test_unknown_city_is_left_to_the_tool(index: Index) -> None:
    r = resolve("Выручка Перми за май 2026", index)  # не похоже ни на что — код не гадает
    assert (r.assumptions, r.clarify) == ([], None)


def test_exact_client_name_needs_no_assumption(index: Index) -> None:
    assert resolve("Сколько купил ООО «Сеть Уют-5»?", index).assumptions == []


# --- агент --------------------------------------------------------------------------------------------------


def test_agent_asks_back_without_model(tmp_path: Path, clean_db: Path) -> None:
    conn = sqlite3.connect(clean_db)
    conn.executemany(
        "INSERT INTO clients (client_id, client_name, region) VALUES (?, ?, ?)",
        [(501, "ООО «Сеть Уют-5»", "Альфа"), (502, "Ресторан «Уют-5»", "Бета")],
    )
    conn.commit()
    conn.close()
    agent, mock = make_agent(tmp_path, clean_db, scripted(text("не должен вызываться")))
    r = agent.ask("Сколько купил Уют 5?")
    assert r.status == "clarify" and "Ресторан «Уют-5»" in r.answer and mock.calls == []


def test_agent_answer_starts_with_assumption(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path, clean_db, scripted(tool_call({"filters": {"region": "Альфа"}}), text("Выручка — 1 300 ₽."))
    )
    r = agent.ask("Выручка Альф?")
    assert r.status == "ok"
    first, second = r.answer.splitlines()[:2]
    assert first == "«Альф» — такого города в данных нет, считаю: Альфа." and second.startswith("Понял как: Альфа")
    assert "Альфа" in mock.calls[0][1]["content"]  # модель получила точное название


def test_no_entity_is_not_zero(tmp_path: Path, clean_db: Path) -> None:
    args = {"filters": {"region": "Омега"}}
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call(args), text("Выручка Омеги — 0 ₽.")))
    r = agent.ask("Выручка Омеги?")
    assert r.status == "unverified" and "0 ₽" in r.issues[0]
    tool_msg = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert tool_msg["outcome"] == "no_entity" and "total" not in tool_msg
    assert tool_msg["known"]["region"] == ["Альфа", "Бета"]
    assert all(c.startswith("Не найдено в данных") for c in tool_msg["caveats"])  # оговорок про чужой срез нет
    good = "Омеги в данных нет. Есть: Альфа, Бета."
    agent, _ = make_agent(tmp_path, clean_db, scripted(tool_call(args), text(good)))
    assert agent.ask("Выручка Омеги?").status == "ok"


def test_period_without_rows_is_its_own_outcome(clean_db: Path) -> None:
    from kp_analyst.metrics.query import query

    assert (
        query(filters={"region": "Альфа"}, month_from="2030-01", month_to="2030-01", db=clean_db).outcome == "no_rows"
    )
    assert query(filters={"region": "Омега"}, db=clean_db).outcome == "no_entity"


_ = DICTS


def test_replacement_respects_word_boundaries(index: Index) -> None:
    r = resolve("Казани мало, а Казан?", index)  # первое — падеж, второе — опечатка
    assert r.question == "Казани мало, а Казань?"
