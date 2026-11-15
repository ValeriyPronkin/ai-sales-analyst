"""S4: guard «числа без данных» (D-8, D-29), агентный цикл на mock, POST /ask."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import CLIENT_NAME, RAW_ORDER_ID
from kp_analyst.agent import Agent, extract_numbers, unverified_numbers
from kp_analyst.agent.loop import TOOL_NAME
from kp_analyst.agent.numbers import UNVERIFIED_MARK
from kp_analyst.config import load_config
from kp_analyst.llm import LLM, ChatResponse, Guard, MockProvider, Pseudonymizer, Usage
from kp_analyst.llm.budget import MSK, Ledger
from kp_analyst.llm.client import Journal

# --- guard чисел -------------------------------------------------------------------------------

SOURCES = [6378071.45, 892127777.81, 12.4, 705.0, 2550000.0]


@pytest.mark.parametrize(
    "text",
    [
        "Выручка Казани за 2025-03 — 6 378 071,45 ₽.",
        "Около 6,38 млн ₽, всего за период 892,1 млн ₽.",
        "6,378,071.45 руб.",
        "Примерно 6 400 000 ₽.",
        "Доля — 12,4 %, дублей 705 строк на 2,55 млн ₽.",
        "За март 2025 года, по правилу D-20, у client#1234 и manager#M77; 01.03.2025; 3 месяца, топ-5.",
    ],
)
def test_confirmed_numbers_pass(text: str) -> None:
    assert unverified_numbers(text, SOURCES) == []


@pytest.mark.parametrize(
    ("text", "bad"),
    [
        ("Выручка — 7 100 000 ₽.", "7 100 000"),
        ("Рост на 15,3 % к прошлому месяцу.", "15,3 %"),
        ("Около 6,5 млн ₽.", "6,5 млн"),
        ("Средний чек 48 213 ₽.", "48 213"),
    ],
)
def test_invented_numbers_flagged(text: str, bad: str) -> None:
    found = unverified_numbers(text, SOURCES)
    assert [n.raw for n in found] == [bad]


def test_enumeration_is_not_one_number() -> None:
    assert [n.candidates[0][0] for n in extract_numbers("статусы 1, 2, 3 и 705", skip_trivial=False)] == [
        1,
        2,
        3,
        705,
    ]


# --- агентный цикл -----------------------------------------------------------------------------

Reply = Callable[[list[dict[str, Any]]], ChatResponse]


def tool_call(args: dict[str, Any], name: str = TOOL_NAME) -> ChatResponse:
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    return ChatResponse(None, tool_calls=[call], usage=Usage(100, 20), model="mock")


def text(t: str) -> ChatResponse:
    return ChatResponse(t, usage=Usage(100, 20), model="mock")


def scripted(*replies: ChatResponse) -> Reply:
    queue = list(replies)
    return lambda _messages: queue.pop(0) if len(queue) > 1 else queue[0]


def make_agent(tmp_path: Path, clean_db: Path, reply: Reply, **kw: Any) -> tuple[Agent, MockProvider]:
    mock = MockProvider(reply)
    llm = LLM(
        load_config(),
        provider_name="deepseek",  # цены настоящие, сеть — mock
        provider=mock,
        guard=Guard(Pseudonymizer.from_clean_db(clean_db)),
        ledger=Ledger(tmp_path / "ledger.sqlite"),
        journal=Journal(tmp_path / "journal.jsonl"),
        now=lambda: dt.datetime(2026, 11, 12, 12, 0, tzinfo=MSK),
    )
    return Agent(llm, **kw), mock


def test_answer_with_number_and_passport(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(tool_call({"filters": {"region": "Альфа"}}), text("Выручка Альфы — 1 300 ₽, у client#1.")),
    )
    r = agent.ask("Какая выручка в Альфе?")
    assert r.status == "ok" and r.unverified == []
    assert "1 300 ₽" in r.answer
    assert CLIENT_NAME in r.answer  # человеку — с настоящим именем
    sent = json.dumps(mock.calls, ensure_ascii=False)
    assert CLIENT_NAME not in sent and RAW_ORDER_ID not in sent  # в LLM — только псевдонимы и агрегаты
    assert "SELECT" not in sent  # SQL паспорта остаётся у человека
    (p,) = r.passports
    conn = sqlite3.connect(clean_db)
    # паспорт воспроизводит число, строки, клиентов и заказы (средний чек, П-14)
    assert conn.execute(p["sql"], p["params"]).fetchone() == (1300, 2, 1, 2)
    conn.close()
    assert r.steps == 2 and r.cost_rub > 0


def test_month_filter_becomes_period(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(tmp_path, clean_db, scripted(tool_call({"filters": {"month": ["2025-02"]}}), text("500 ₽.")))
    (p,) = agent.ask("Выручка за февраль?").passports
    assert p["period"] == {"month_from": "2025-02", "month_to": "2025-02"} and p["total"] == 500


@pytest.mark.parametrize(
    ("args", "period", "month_filter", "line"),
    [
        # «август против июля»: подряд идущие месяцы — период, а не фильтр (D-36, кадр на видео)
        (
            {"filters": {"month": ["2025-08", "2025-07"]}, "by": ["month"]},
            ("2025-07", "2025-08"),
            None,
            "Понял как: все регионы, июль — август 2025, выручка по месяцам",
        ),
        (
            {"filters": {"month": ["2024-12", "2025-01"]}},
            ("2024-12", "2025-01"),
            None,
            "Понял как: все регионы, декабрь 2024 — январь 2025, выручка",
        ),
        # с разрывом — фильтр остаётся, период сужается до крайних месяцев
        (
            {"filters": {"month": ["2025-01", "2025-03"]}, "by": ["month"]},
            ("2025-01", "2025-03"),
            ["2025-01", "2025-03"],
            "Понял как: все регионы, январь 2025 и март 2025, выручка по месяцам",
        ),
    ],
)
def test_months_go_to_period_not_filter(
    args: dict[str, Any], period: tuple[str, str], month_filter: list[str] | None, line: str
) -> None:
    from kp_analyst.agent.loop import months_to_period, understood_text

    filters, rest = dict(args["filters"]), {k: v for k, v in args.items() if k != "filters"}
    months_to_period(filters, rest)
    assert (rest["month_from"], rest["month_to"]) == period
    assert filters.get("month") == month_filter
    u = {"filters": filters, "month_from": period[0], "month_to": period[1], "by": rest.get("by", [])}
    assert understood_text(u) == line


def test_shares_come_from_tool(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path, clean_db, scripted(tool_call({"by": ["region"]}), text("Альфа — 65 % выручки, Бета — 35 %."))
    )
    r = agent.ask("Доли регионов?")
    assert r.status == "ok"
    tool_msg = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert [row["share_pct"] for row in tool_msg["rows"]] == [65.0, 35.0]


def test_invented_number_retried_then_fixed(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(tool_call({}), text("Выручка 2 000 ₽, рост 17 %."), text("Выручка 2 000 ₽.")),
    )
    r = agent.ask("Выручка?")
    assert r.status == "ok"
    assert r.answer == "Понял как: все регионы, весь период данных, выручка\n\nВыручка 2 000 ₽."
    assert "17 %" in mock.calls[-1][-1]["content"]  # модели сказали, какое число не подтверждено


def test_invented_number_marked_after_retry(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Выручка 2 000 ₽, рост 17 %.")))
    r = agent.ask("Выручка?")
    assert r.status == "unverified" and r.unverified == ["17 %"]
    assert f"17 %{UNVERIFIED_MARK}" in r.answer


def test_number_without_any_tool_call_is_flagged(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(tmp_path, clean_db, scripted(text("Выручка примерно 5 000 000 ₽.")))
    r = agent.ask("Выручка?")
    # I-13: было «unverified» с пометкой; ответ о данных без расчёта теперь не показывается вовсе
    assert r.status == "no_answer" and "5 000 000" not in r.answer


def test_tool_errors_go_back_to_model(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(tool_call({"by": ["client_name"]}), tool_call({}, name="run_sql"), text("Не получилось.")),
    )
    r = agent.ask("Выручка по именам клиентов?")
    assert r.status == "ok" and r.passports == []
    tool_msgs = [json.loads(m["content"]) for m in mock.calls[-1] if m["role"] == "tool"]
    assert "неизвестное измерение" in tool_msgs[0]["error"] and "run_sql" in tool_msgs[1]["error"]


def test_no_entity_outcome_reaches_model(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path, clean_db, scripted(tool_call({"filters": {"region": "Омега"}}), text("Региона Омега нет."))
    )
    agent.ask("Выручка в Омеге?")
    tool_msg = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert tool_msg["outcome"] == "no_entity"


def test_step_limit_gives_no_answer(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call({})), max_steps=3)
    r = agent.ask("Выручка?")
    assert r.status == "no_answer" and len(mock.calls) == 3
    assert "Не досчитано" in r.answer and len(r.passports) == 3


def test_deadline_stops_loop(tmp_path: Path, clean_db: Path) -> None:
    ticks = iter(range(0, 1000, 50))
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call({})), clock=lambda: float(next(ticks)))
    r = agent.ask("Выручка?")
    assert r.status == "no_answer" and len(mock.calls) <= 3


def test_provider_failure_is_an_answer(tmp_path: Path, clean_db: Path) -> None:
    def boom(_messages: list[dict[str, Any]]) -> ChatResponse:
        raise RuntimeError("нет ключа в переменной DEEPSEEK_API_KEY")

    agent, _ = make_agent(tmp_path, clean_db, boom)
    r = agent.ask("Выручка?")
    assert r.status == "error" and "Модель недоступна" in r.answer


def test_budget_refusal_is_an_answer(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(tmp_path, clean_db, scripted(text("x")))
    agent.llm.ledger.record(dt.datetime(2026, 11, 12, 9, 0, tzinfo=MSK), "q-limit", "deepseek", "m", 4.9999)
    r = agent.ask("Выручка?", question_id="q-limit")
    assert r.status == "budget" and "лимит" in r.answer and mock.calls == []


# --- POST /ask ---------------------------------------------------------------------------------


def test_ask_endpoint_on_mock(tmp_path: Path, clean_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import kp_analyst.llm.client as client_mod
    from kp_analyst.app import app

    monkeypatch.setenv("KP_PROVIDER", "mock")
    monkeypatch.setattr(client_mod, "BUILD_DIR", tmp_path)
    resp = TestClient(app).post("/ask", json={"question": "Какая выручка?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok" and "2 000,00 ₽" in body["answer"]
    assert body["passports"][0]["total"] == 2000 and body["model"] == "mock"
    assert (tmp_path / "journal.jsonl").exists()


def test_ask_without_data_is_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kp_analyst.app import app

    monkeypatch.setenv("KP_CLEAN_DB", str(tmp_path / "missing.db"))
    assert TestClient(app).post("/ask", json={"question": "?"}).status_code == 503
    assert TestClient(app).post("/ask", json={"question": ""}).status_code == 422


def test_index_page_served() -> None:
    from kp_analyst.app import app

    resp = TestClient(app).get("/")
    assert resp.status_code == 200 and "text/html" in resp.headers["content-type"]
    assert 'id="question"' in resp.text and "/ask" in resp.text and "Считал так" in resp.text
    assert "<script src=" not in resp.text  # без внешних скриптов: страница работает в контуре без интернета


# --- правки по просмотру 12.11: год, оговорки, возвраты, имя модели ------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Сколько Самара наторговала в феврале?", ("2025-02", ())),  # синтетика: данные 2025-01…2025-02
        ("Выручка в январе 2025?", None),
        ("Выручка в феврале этого года?", None),
        ("Выручка за 2025-02?", None),
        ("Какая маржа?", None),
        ("Выручка в мае?", None),  # мая нет в данных
    ],
)
def test_month_without_year(question: str, expected: tuple[str, tuple[str, ...]] | None) -> None:
    from kp_analyst.agent.question import month_without_year

    got = month_without_year(question, "2025-01", "2025-02")
    assert (got.chosen, got.others) == expected if expected else got is None


def test_month_without_year_two_years() -> None:
    from kp_analyst.agent.question import missing_years, month_without_year

    a = month_without_year("Сколько Самара наторговала в феврале?", "2025-01", "2026-10")
    assert a is not None and (a.chosen, a.others) == ("2026-02", ("2025-02",))
    assert "2025-02" in a.hint() and "Год не указан — считаю 2026-02" in a.hint()
    assert missing_years("Год не указан — считаю 2026-02: 4,63 млн ₽.", a) == ["2025-02"]
    assert missing_years("Год не указан — считаю 2026-02: 4,63 млн. За 2025-02: 4,1 млн.", a) == []


def _q(month: str) -> ChatResponse:
    return tool_call({"filters": {"region": "Альфа"}, "month_from": month, "month_to": month})


def test_question_without_year_names_assumption(
    tmp_path: Path, clean_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В данных два «февраля» → подсказка модели; ответ без второго года — повтор."""
    import kp_analyst.agent.loop as loop_mod

    monkeypatch.setattr(loop_mod, "data_coverage", lambda: ("2024-01", "2025-02"))
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(
            _q("2025-02"),
            text("Год не указан — считаю 2025-02. Выручка Альфы — 300 ₽."),
            _q("2024-02"),
            text("Год не указан — считаю 2025-02. Выручка Альфы — 300 ₽. За 2024-02 данных нет."),
        ),
    )
    r = agent.ask("Сколько Альфа наторговала в феврале?")
    first = mock.calls[0]
    assert any(m["role"] == "system" and "2024-02" in m["content"] for m in first[1:])  # подсказка о годах
    assert "Год не указан" in mock.calls[2][-1]["content"]  # повтор: не дан второй год
    assert r.status == "ok" and r.issues == []


def test_year_still_missing_after_retry_is_flagged(
    tmp_path: Path, clean_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kp_analyst.agent.loop as loop_mod

    monkeypatch.setattr(loop_mod, "data_coverage", lambda: ("2024-01", "2025-02"))
    agent, _ = make_agent(tmp_path, clean_db, scripted(_q("2025-02"), text("Выручка Альфы — 300 ₽.")))
    r = agent.ask("Сколько Альфа наторговала в феврале?")
    assert r.status == "unverified" and "не назван год" in r.issues[0]


def test_unproven_no_effect_claim_retried(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(
            tool_call({}),
            text("Выручка 2 000 ₽. Клиенты без CRM на итог не влияют."),
            text("Выручка 2 000 ₽. Есть продажи клиентов без CRM, их регион не известен."),
        ),
    )
    r = agent.ask("Выручка?")
    assert "не влияют" in mock.calls[-1][-1]["content"] and r.status == "ok"


def test_returns_reach_model_and_passport(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(
            tool_call({"filters": {"region": "Альфа"}, "month_from": "2025-02", "month_to": "2025-02"}),
            text("300 ₽; возвраты 30 ₽, не вычтены."),
        ),
    )
    r = agent.ask("Выручка Альфы за 2025-02?")
    tool_msg = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert tool_msg["returns"]["amount"] == 30.0 and r.status == "ok"
    assert r.passports[0]["returns"]["amount"] == 30.0


def test_same_model_name_in_header_and_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    from kp_analyst.agent.loop import served_model
    from kp_analyst.app import app

    monkeypatch.delenv("KP_PROVIDER", raising=False)
    health = TestClient(app).get("/health").json()
    cfg = load_config().provider()
    assert health["model"] == served_model(cfg) == (cfg.extra or {}).get("served_as", cfg.model)


# --- разговор с уточнениями (D-32) ---------------------------------------------------------------


def conversational_mock(messages: list[dict[str, Any]]) -> ChatResponse:
    """Mock, который ведёт себя как модель: берёт контекст из системной строки и меняет только названное."""
    import re as _re

    last = messages[-1]
    if last["role"] == "tool":
        data = json.loads(last["content"])
        return text(f"Выручка — {data['total']:,.0f} ₽.".replace(",", " "))
    question = next(m["content"] for m in reversed(messages) if m["role"] == "user")
    ctx_msg = next((m["content"] for m in messages if m["role"] == "system" and "Контекст" in m["content"]), "")
    ctx = json.loads(ctx_msg[ctx_msg.index("{") : ctx_msg.rindex("}") + 1]) if ctx_msg else {}
    region = (ctx.get("filters") or {}).get("region", [None])[0]
    month = ctx.get("month_from")
    for name in ("Альфа", "Бета"):
        if name[:3].lower() in question.lower():
            region = name
    hint = next((m["content"] for m in messages if m["content"].startswith("В вопросе месяц без года")), "")
    found = _re.findall(r"\d{4}-\d{2}", hint) or _re.findall(r"\d{4}-\d{2}", question)
    if found:
        month = found[-1]
    args: dict[str, Any] = {"filters": {"region": region}} if region else {}
    if month:
        args |= {"month_from": month, "month_to": month}
    return tool_call(args)


def test_chain_of_three_followups(tmp_path: Path, clean_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """«Альфа за 2025-02?» → «А по Бете?» → «А в январе?»: контекст идёт через API, ответ — по срезу."""
    import kp_analyst.app as app_mod
    import kp_analyst.llm.client as client_mod

    monkeypatch.setattr(client_mod, "BUILD_DIR", tmp_path)
    monkeypatch.setattr(
        app_mod, "build_agent", lambda _name=None: make_agent(tmp_path, clean_db, conversational_mock)[0]
    )
    client = TestClient(app_mod.app)

    first = client.post("/ask", json={"question": "Сколько Альфа наторговала за 2025-02?"}).json()
    assert first["answer"].startswith("Понял как: Альфа, февраль 2025, выручка")
    assert first["understood"]["filters"] == {"region": ["Альфа"]} and "300 ₽" in first["answer"]

    second = client.post("/ask", json={"question": "А по Бете?", "context": first["understood"]}).json()
    assert second["answer"].startswith("Понял как: Бета, февраль 2025, выручка")
    assert second["passports"][0]["total"] == 200  # Бета 2025-02: строка с пустым статусом

    third = client.post("/ask", json={"question": "А в январе?", "context": second["understood"]}).json()
    assert third["answer"].startswith("Понял как: Бета, январь 2025, выручка")  # год — из прошлого вопроса
    assert third["passports"][0]["total"] == 500 and third["status"] == "ok"


def test_followup_without_previous_question_asks_back(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(tmp_path, clean_db, conversational_mock)
    r = agent.ask("А по Казани?")
    assert r.status == "clarify" and "Уточните" in r.answer and r.answer.startswith("Понял как:")
    assert mock.calls == [] and r.understood is None  # не гадаем и не тратим вызов модели


def test_context_goes_to_model_as_aggregates_only(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(tmp_path, clean_db, conversational_mock)
    ctx = {"metric": "revenue", "filters": {"client": ["client#1"]}, "month_from": "2025-02", "month_to": "2025-02"}
    agent.ask("А за январь 2025?", context=ctx)
    sent = json.dumps(mock.calls, ensure_ascii=False)
    assert "client#1" in sent and CLIENT_NAME not in sent


@pytest.mark.parametrize(
    "ctx",
    [
        {"metric": "margin"},
        {"filters": {"client_name": ["x"]}},
        {"month_from": "2025-1"},
        {"rows": [{"order_id": "1"}]},
        {"filters": {"region": ["x" * 200]}},
    ],
)
def test_bad_context_dropped_not_422(ctx: dict[str, Any], clean_db: Path) -> None:
    """Б-1 (D-52): непринятый контекст — не ошибка человеку: вопрос как новый, со строкой «не учтён»; в модель
    контекст не уходит (уточнение без контекста — переспрос без вызова модели)."""
    from kp_analyst.app import app

    resp = TestClient(app).post("/ask", json={"question": "А по Бете?", "context": ctx})
    assert resp.status_code == 200
    body = resp.json()
    assert body["answer"].startswith("Предыдущий вопрос не учтён") and body["status"] == "clarify"


def test_understood_line_written_by_code_not_model(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(
        tmp_path,
        clean_db,
        scripted(tool_call({"filters": {"region": "Бета"}}), text("Понял как: Альфа, март.\nВыручка 700 ₽.")),
    )
    r = agent.ask("Выручка Беты?")
    assert r.answer.splitlines()[0] == "Понял как: Бета, весь период данных, выручка"
    assert r.answer.count("Понял как") == 1


# --- месяц без года, которого нет в последнем году выгрузки (O-11, D-47) --------------------------------


def test_month_absent_in_latest_year() -> None:
    from kp_analyst.agent.question import missing_years, month_without_year

    a = month_without_year("Какая выручка в ноябре?", "2024-12", "2026-10")
    assert a is not None and (a.chosen, a.others, a.absent) == ("2025-11", (), "2026-11")
    assert a.absent_line("2026-10-31") == (
        "Год не указан. Ноября 2026 в данных нет, выгрузка до 31.10.2026; ноябрь 2025 — считаю его."
    )
    assert missing_years("Выручка — 32,6 млн ₽.", a) == []  # выбранный год называет строка от кода
    # месяц есть в последнем году — прежнее допущение D-31, без «нет в данных»
    feb = month_without_year("выручка в феврале", "2025-01", "2026-10")
    assert feb is not None and feb.absent is None and feb.absent_line("2026-10-31") is None
    # несколько прошлых лет: отсутствие названо, прошлые годы — как в D-31
    many = month_without_year("выручка в ноябре", "2023-01", "2026-10")
    assert many is not None and many.absent == "2026-11" and missing_years("2025-11", many) == ["2024-11", "2023-11"]
    # уточнение с годом из контекста — без строки
    from kp_analyst.agent.question import month_from_context

    ctx = month_from_context("А в ноябре?", "2025-10", "2024-12", "2026-10")
    assert ctx is not None and ctx.absent_line("2026-10-31") is None


def test_agent_says_month_absent_first(tmp_path: Path, clean_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import kp_analyst.agent.loop as loop_mod

    monkeypatch.setattr(loop_mod, "data_coverage", lambda: ("2024-12", "2025-02"))
    monkeypatch.setattr(loop_mod, "data_last_date", lambda: "2025-02-28")
    agent, mock = make_agent(tmp_path, clean_db, scripted(_q("2024-12"), text("Выручка Альфы за 2024-12: продаж нет.")))
    r = agent.ask("Сколько Альфа наторговала в декабре?")
    assert r.answer.splitlines()[0] == (
        "Год не указан. Декабря 2025 в данных нет, выгрузка до 28.02.2025; декабрь 2024 — считаю его."
    )
    assert any(m["role"] == "system" and "2025-12" in m["content"] for m in mock.calls[0][1:])


# --- квартал без года (D-51): то же правило, что месяц (D-31, D-47) -----------------------------------------


@pytest.mark.parametrize(
    ("question", "chosen", "others", "absent"),
    [
        ("Какой процент возвратов за третий квартал?", "2026-07..2026-09", ("2025-07..2025-09",), None),
        ("выручка в 3 квартале", "2026-07..2026-09", ("2025-07..2025-09",), None),
        ("выручка за 3-й квартал", "2026-07..2026-09", ("2025-07..2025-09",), None),
        ("Q2 по регионам", "2026-04..2026-06", ("2025-04..2025-06",), None),
        ("в четвёртом квартале", "2025-10..2025-12", (), "2026-10..2026-12"),
        ("IV квартал", "2025-10..2025-12", (), "2026-10..2026-12"),
    ],
)
def test_quarter_without_year(question: str, chosen: str, others: tuple[str, ...], absent: str | None) -> None:
    from kp_analyst.agent.question import month_without_year

    a = month_without_year(question, "2024-12", "2026-10")
    assert a is not None and (a.kind, a.chosen, a.others, a.absent) == ("quarter", chosen, others, absent)


def test_quarter_with_year_or_absent_line() -> None:
    from kp_analyst.agent.question import missing_years, month_without_year

    assert month_without_year("выручка за третий квартал 2025", "2024-12", "2026-10") is None
    assert month_without_year("сравни кварталы", "2024-12", "2026-10") is None
    q4 = month_without_year("выручка в IV квартале", "2024-12", "2026-10")
    assert q4 is not None and q4.absent_line("2026-10-31") == (
        "Год не указан. IV квартала 2026 в данных нет целиком, выгрузка до 31.10.2026; IV квартал 2025 — считаю его."
    )
    q3 = month_without_year("третий квартал", "2024-12", "2026-10")
    assert q3 is not None and q3.absent_line("2026-10-31") is None
    assert "Год не указан — считаю 2026-07..2026-09" in q3.hint()
    assert missing_years("Год не указан — считаю 2026-07..2026-09: 1,47 %.", q3) == ["2025-07..2025-09"]


def test_year_after_month_before_dash_is_a_date() -> None:
    """I-13: «февраль 2026 — 26,05 млн ₽» — год не берёт «млн» у следующего числа (было «2026 [не подтверждено]»)."""
    assert (
        unverified_numbers("февраль 2026 — 26,05 млн ₽; в марте 2025 – 30,71 млн ₽", [26_050_000.0, 30_710_000.0]) == []
    )
    # без месяца правило диапазона прежнее
    assert unverified_numbers("1,17 → 0,79 млн ₽", [1_170_000.0, 790_000.0]) == []


def test_day_month_dates_are_not_numbers() -> None:
    """I-16: «к 18.10», «25.09–30.09.2026», «19–25.10», «1–25 октября» — даты, а не числа ответа."""
    text = "Факт к 18.10 — 2,41 млн ₽; отгрузки 25.09–30.09.2026; неделя 19–25.10.2026; за 1–25 октября 25 млн ₽"
    assert [n.raw for n in unverified_numbers(text, [2_410_000.0, 25_000_000.0])] == []
    assert [n.raw for n in unverified_numbers("выросло на 12.5 млн ₽", [1.0])] == ["12.5 млн"]  # не дата


def test_round_count_without_calculation_is_not_confirmed() -> None:
    """Задание 11, п.1: «примерно 50 клиентов» — в фактах только 45, 48, 53 (счёт других строк) — не подтверждено."""
    src = [45.0, 48.0, 53.0, 318_600_000.0]
    assert [n.raw for n in unverified_numbers("примерно 50 клиентов дают 80 % выручки", src)] == ["50", "80 %"]
    assert unverified_numbers("около 48 клиентов", src) == []  # точное число из расчёта — подтверждено
    # большие круглые числа и суммы — с прежним допуском округления
    assert unverified_numbers("около 1 500 клиентов, 318,6 млн ₽", [1510.0, 318_600_000.0]) == []


def test_range_number_takes_next_unit() -> None:
    """D-65: «1,17 → 0,79 млн ₽», «1,47–1,18 млн» — первое число в млн; через запятую — нет (единица не очевидна)."""
    src = [1_170_000.0, 790_000.0, 1_470_000.0, 1_180_000.0]
    assert unverified_numbers("1,17 → 0,79 млн ₽; 1,47–1,18 млн ₽", src) == []
    assert [n.raw for n in unverified_numbers("было 1,17, стало 0,79 млн", src)] == ["1,17"]
