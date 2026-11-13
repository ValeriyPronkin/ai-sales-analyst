"""П-1…П-5, П-11, П-12, П-13, П-18 (D-57): подписи менеджеров от кода, без псевдонимов и технических имён."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS, make_source
from kp_analyst.agent.entities import load_managers, resolve_manager
from kp_analyst.agent.loop import CHECKER_TALK, technical_names, with_understood_line
from kp_analyst.etl.build import build
from kp_analyst.llm.guard import Pseudonymizer
from test_agent import make_agent, scripted, text, tool_call


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Тёзки M3 (Альфа) и M4 (Бета); M5 из Беты продаёт клиенту Альфы; M6 уволена."""
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.executemany(
        "INSERT INTO managers VALUES (?,?,?,?,?,?)",
        [
            ("M3", "Примеров Артём Петрович", "Альфа", "", "2020-01-01", None),
            ("M4", "Примеров Артём Петрович", "Бета", "", "2020-01-01", None),
            ("M5", "Чужаков Олег Иванович", "Бета", "", "2020-01-01", None),
            ("M6", "Ушедшая Анна Петровна", "Альфа", "", "2020-01-01", "2025-01-31"),
        ],
    )
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_labels_by_directory(db: Path) -> None:
    p = Pseudonymizer.from_clean_db(db)
    out = p.reveal("manager#M3, manager#M4, manager#?, manager#M99, manager#M5, client#777", region="Альфа")
    assert out == (
        "Примеров А.П. (M3, Альфа), Примеров А.П. (M4, Бета), без менеджера, M99 (нет в справочнике менеджеров), "
        "Чужаков О.И. (Бета), клиент 777 (нет в CRM)"
    )
    assert "manager#" not in out and "client#" not in out
    assert p.reveal("manager#M5", region="Бета") == "Чужаков О.И."  # свой город — без пометки
    assert "Примеров Артём Петрович" not in p.forward  # тёзок нельзя скрыть по имени — нельзя различить


def test_checker_talk_and_technical_names() -> None:
    assert CHECKER_TALK.search("Признаю ошибку формулировки: я сказал «нет менеджера»")
    assert CHECKER_TALK.search("…у manager#X — пересобираю ответ по списку полей")
    assert not CHECKER_TALK.search("Выручка выросла на 5 %, лидер — Казань.")
    assert technical_names("доля per_day_change_pct, returns.pct_of_revenue в sales.db; plan_fact; manager#КОД") == [
        "manager#КОД",
        "per_day_change_pct",
        "plan_fact",
        "returns.pct_of_revenue",
        "sales.db",
    ]
    assert technical_names("У client#12 и manager#M7 выручка 5,4 млн ₽; т.е. рост 12.5 %.") == []


def test_inline_understood_from_model_removed() -> None:
    out = with_understood_line(
        "Год не указан — считаю 2026-09. Понял как: Казань, сентябрь\nВыручка — 5 ₽.", "Понял как: X"
    )
    assert out == "Понял как: X\n\nГод не указан — считаю 2026-09.\nВыручка — 5 ₽."


def test_answer_with_checker_talk_retried(tmp_path: Path, db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        db,
        scripted(
            tool_call({}),
            text("Признаю ошибку: я сказал не то. Выручка — 2 000 ₽."),
            text("Выручка — 2 000 ₽."),
        ),
    )
    r = agent.ask("Какая выручка за всё время?")
    assert "сразу ему" in mock.calls[2][-1]["content"] and r.status == "ok" and "Признаю" not in r.answer


def test_manager_by_surname(db: Path) -> None:
    ms = load_managers(db)
    one = resolve_manager("Сколько продал Чужаков?", ms, set())
    assert one.clarify is None and "Чужаков Олег Иванович" in one.question
    twins = resolve_manager("Как работает Примеров?", ms, set())
    assert twins.clarify is None and twins.hint and "M3 Примеров А.П. (Альфа)" in twins.hint
    none = resolve_manager("Петрова, выручка за март?", ms, set())
    assert none.clarify and none.clarify.startswith("Менеджера с фамилией Петрова в справочнике нет")
    assert "M6 Ушедшая А.П. (Альфа, увольнение 2025-01-31)" in none.clarify  # отчество от «Петров»
    assert resolve_manager("Выручка Альфы за март", ms, set()).clarify is None
