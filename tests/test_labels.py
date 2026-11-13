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
            ("M8", "Сидорова Ольга Ивановна", "Альфа", "", "2020-01-01", None),
            ("M9", "Сидоров Иван Олегович", "Бета", "", "2020-01-01", None),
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


@pytest.mark.parametrize(
    "talk",
    [
        "Поправка к формулировке: я написал не «в выгрузке нет».",
        "Я написал неточно.",
        "Признаю: формулировка была неверной.",
        "Исправляю ответ.",
        "Перепроверяю по данным.",
        "Уточняю формулировку.",
        "В прошлом ответе было иначе.",
        "Моя ошибка — не тот месяц.",
    ],
)
def test_each_checker_phrase_found_and_cut(talk: str) -> None:
    """07, п.1 (D-63): фраза, обращённая к проверке или к своему прошлому ответу, — найдена и вырезана."""
    from kp_analyst.agent.loop import cut_checker_talk

    assert CHECKER_TALK.search(talk)
    assert cut_checker_talk(f"{talk} Выручка Альфы — 1 300 ₽.") == "Выручка Альфы — 1 300 ₽."


@pytest.mark.parametrize(
    "fine",
    ["Исправлен масштаб: 3 строки, склад W01.", "Уточните, пожалуйста, город.", "Ошибки в данных: дубли 705 строк."],
)
def test_ordinary_sentences_kept(fine: str) -> None:
    from kp_analyst.agent.loop import cut_checker_talk

    assert not CHECKER_TALK.search(fine) and cut_checker_talk(fine) == fine


def test_talk_cut_when_retry_did_not_help(tmp_path: Path, db: Path) -> None:
    agent, _ = make_agent(
        tmp_path,
        db,
        scripted(
            tool_call({}),
            text("Поправка к формулировке: я написал не то. Выручка — 2 000 ₽."),
            text("Поправка к формулировке: теперь верно. Выручка — 2 000 ₽."),
        ),
    )
    r = agent.ask("Какая выручка за всё время?")
    assert r.status == "ok" and "Поправка" not in r.answer and "Выручка — 2 000 ₽." in r.answer


@pytest.mark.parametrize(
    ("question", "code"),
    [
        ("Сколько продал Чужаков?", "Чужаков Олег Иванович"),
        ("Что у Чужакова?", "Чужаков Олег Иванович"),
        ("Сколько клиентов у Сидоровой?", "Сидорова Ольга Ивановна"),
        ("Выполнила ли план по менеджеру Сидоровой?", "Сидорова Ольга Ивановна"),
        ("Сравни с Сидоровым", "Сидоров Иван Олегович"),
        ("Что у Сидорова?", "Сидоров Иван Олегович"),
        ("Отдай клиентов Чужакову", "Чужаков Олег Иванович"),
    ],
)
def test_surname_in_any_case(db: Path, question: str, code: str) -> None:
    """07, п.2 (D-63): фамилия в косвенном падеже → начальная форма нужного рода → ФИО из справочника."""
    r = resolve_manager(question, load_managers(db), set())
    assert r.clarify is None and r.hint is None and code in r.question


def test_unknown_surname_in_oblique_case(db: Path) -> None:
    r = resolve_manager("Как дела у менеджера Петровой?", load_managers(db), set())
    assert r.clarify and r.clarify.startswith("Менеджера с фамилией Петрова в справочнике нет. Похожие:")
    r2 = resolve_manager("Как работает менеджер Кузнецова?", load_managers(db), set())
    assert r2.clarify and r2.clarify.startswith("Менеджера с фамилией Кузнецова в справочнике нет")


def test_no_names_claim_retried() -> None:
    from kp_analyst.agent.loop import NO_NAMES_CLAIM

    assert NO_NAMES_CLAIM.search("Фамилий в данных нет, менеджеры обозначены кодами.")
    assert NO_NAMES_CLAIM.search("В выгрузке есть только коды менеджеров.")
    assert not NO_NAMES_CLAIM.search("Лидер — Сидорова О.И., 1 300 ₽.")


@pytest.mark.parametrize("question", ["Кто из менеджеров не выполнил план?", "Сидорова выполнила план за январь?"])
def test_plan_by_manager_said_by_code(tmp_path: Path, db: Path, question: str) -> None:
    """07, п.3 (D-63): вопрос связывает план и менеджера — первая строка от кода «плана по менеджерам нет»."""
    from kp_analyst.agent.loop import PLAN_BY_MANAGER_LINE

    agent, mock = make_agent(tmp_path, db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    r = agent.ask(question)
    assert r.answer.splitlines()[0] == PLAN_BY_MANAGER_LINE
    assert any("Плана по менеджерам нет" in str(m.get("content")) for m in mock.calls[0])


def test_plan_without_manager_no_line(tmp_path: Path, db: Path) -> None:
    from kp_analyst.agent.loop import PLAN_BY_MANAGER_LINE

    agent, _ = make_agent(tmp_path, db, scripted(tool_call({}), text("Выручка — 2 000 ₽.")))
    assert PLAN_BY_MANAGER_LINE not in agent.ask("Выполнили план в январе?").answer


def test_gender_from_patronymic_reaches_model_not_fio(tmp_path: Path, db: Path) -> None:
    """07, п.4 (D-63): род менеджера — по отчеству, в справке о менеджерах; ФИО и отчество в модель не уходят."""
    import json

    from kp_analyst.metrics.query import gender_by_patronymic

    assert gender_by_patronymic("Сидорова Ольга Ивановна") == "женский"
    assert gender_by_patronymic("Сидоров Иван Олегович") == "мужской"
    assert gender_by_patronymic("Сидоров") is None
    agent, mock = make_agent(
        tmp_path, db, scripted(tool_call({"filters": {"manager": "manager#M7"}}), text("manager#M7 — 2 000 ₽."))
    )
    agent.ask("Сколько продал Тестов?")
    payload = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert payload["managers"]["manager#M7"]["gender"] == "мужской"
    sent = json.dumps(mock.calls, ensure_ascii=False)
    assert "Пётр" not in sent and "Сергеевич" not in sent


def test_gender_mark_never_reaches_human(tmp_path: Path, db: Path) -> None:
    """08, п.3 (D-65): пометка рода для модели — «(ж)», «(женский)» — вырезается после подписи."""
    agent, _ = make_agent(
        tmp_path,
        db,
        scripted(
            tool_call({"filters": {"manager": "manager#M7"}}),
            text("Сильнее всего просел manager#M7 (м); у manager#M3 (женский род) — рост."),
        ),
    )
    r = agent.ask("Кто сильнее всего просел?")
    assert "(м)" not in r.answer and "(женский род)" not in r.answer
    assert "Тестов П.С. — " not in r.answer and "Тестов П.С.;" in r.answer.replace(" ;", ";")


def test_plan_by_manager_not_repeated_by_model(tmp_path: Path, db: Path) -> None:
    """08, п.4 (D-65): строку «плана по менеджерам нет» пишет код — такое же предложение модели вырезается."""
    from kp_analyst.agent.loop import PLAN_BY_MANAGER_LINE

    agent, _ = make_agent(
        tmp_path,
        db,
        scripted(
            tool_call({}),
            text("Плана по менеджерам в выгрузке нет, поэтому сравниваю с прошлым месяцем. Выручка — 2 000 ₽."),
        ),
    )
    r = agent.ask("Кто из менеджеров не выполнил план?")
    assert r.answer.count("Плана по менеджерам") == 1 and r.answer.splitlines()[0] == PLAN_BY_MANAGER_LINE
    assert "Выручка — 2 000 ₽." in r.answer


def test_city_words_in_cases_are_not_surnames(db: Path) -> None:
    """08 (D-65): «менеджеров Набережных Челнов» — город в родительном, а не фамилия «Челнов»."""
    from kp_analyst.agent.entities import known_word_forms

    ms = load_managers(db)
    ns = known_word_forms(["Набережные Челны", "Нижний Новгород"])
    r = resolve_manager("Кто из менеджеров Набережных Челнов сильнее всего просел?", ms, ns)
    assert r.clarify is None and r.question.endswith("просел?")
    assert resolve_manager("Как работает менеджер Челнов?", ms, set()).clarify  # без знания городов — переспрос
