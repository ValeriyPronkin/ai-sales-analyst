"""Тесты CONSTRAINTS для обёртки LLM: сырые строки, ПДн, лимит расходов (I-11, I-12)."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import CLIENT_INN, CLIENT_NAME, CLIENT_PHONE, MANAGER_FIO, RAW_ORDER_ID
from kp_analyst.config import load_config
from kp_analyst.llm import LLM, BudgetExceeded, Guard, MockProvider, Pseudonymizer, RawDataError, mask_pii
from kp_analyst.llm.budget import MSK, Ledger, night_start
from kp_analyst.llm.client import Journal
from kp_analyst.metrics import query


def make_llm(tmp_path: Path, clean_db: Path | None = None, now: dt.datetime | None = None) -> tuple[LLM, MockProvider]:
    mock = MockProvider("ок")
    guard = Guard(Pseudonymizer.from_clean_db(clean_db) if clean_db else Pseudonymizer())
    moment = now or dt.datetime(2026, 11, 12, 12, 0, tzinfo=MSK)
    llm = LLM(
        load_config(),
        provider_name="deepseek",  # цены настоящие, сеть — mock
        provider=mock,
        guard=guard,
        ledger=Ledger(tmp_path / "ledger.sqlite"),
        journal=Journal(tmp_path / "journal.jsonl"),
        now=lambda: moment,
    )
    return llm, mock


def sent(mock: MockProvider) -> str:
    return json.dumps(mock.calls, ensure_ascii=False)


# --- 1. Сырые строки данных не уходят в LLM -------------------------------------------------------


def raw_row(clean_db: Path) -> dict[str, Any]:
    conn = sqlite3.connect(clean_db)
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM sales WHERE order_id = ?", (RAW_ORDER_ID,)).fetchone())
    conn.close()
    return row


def test_raw_row_in_tool_result_is_rejected_before_call(tmp_path: Path, clean_db: Path) -> None:
    llm, mock = make_llm(tmp_path, clean_db)
    for content in (raw_row(clean_db), [raw_row(clean_db)], json.dumps({"rows": [raw_row(clean_db)]})):
        with pytest.raises(RawDataError, match="order_id"):
            llm.chat("q1", [{"role": "user", "content": "выручка?"}, {"role": "tool", "content": content}])
    assert mock.calls == []


def test_long_list_in_tool_result_is_rejected(tmp_path: Path) -> None:
    llm, mock = make_llm(tmp_path)
    rows = [{"revenue": i} for i in range(500)]
    with pytest.raises(RawDataError, match="агрегаты"):
        llm.chat("q1", [{"role": "tool", "content": {"rows": rows}}])
    assert mock.calls == []


def test_query_result_goes_through_without_raw_values(tmp_path: Path, clean_db: Path) -> None:
    llm, mock = make_llm(tmp_path, clean_db)
    payload = query(by=["client", "manager"], db=clean_db).to_llm_payload()
    llm.chat("q1", [{"role": "user", "content": "кто главный клиент?"}, {"role": "tool", "content": payload}])
    text = sent(mock)
    assert RAW_ORDER_ID not in text
    for secret in (CLIENT_NAME, CLIENT_PHONE, CLIENT_INN, MANAGER_FIO):
        assert secret not in text
    assert "client#1" in text and "manager#M7" in text


# --- 2. ПДн маскируются до LLM -------------------------------------------------------------------


def test_pii_masked_in_prompt(tmp_path: Path, clean_db: Path) -> None:
    llm, mock = make_llm(tmp_path, clean_db)
    question = (
        f"Что с клиентом {CLIENT_NAME}? Его менеджер {MANAGER_FIO}. Ещё Иванов Иван Иванович, "
        "ИП Сидоров С.С. и А.Б. Кузнецова, тел. 8 912 000-11-22, почта ivanov@mail.ru, ИНН 7701234567."
    )
    llm.chat("q1", [{"role": "user", "content": question}])
    text = sent(mock)
    for secret in (
        CLIENT_NAME,
        MANAGER_FIO,
        "Иванов Иван Иванович",
        "Сидоров С.С.",
        "А.Б. Кузнецова",
        "8 912 000-11-22",
        "ivanov@mail.ru",
        "7701234567",
    ):
        assert secret not in text, secret
    assert "client#1" in text and "manager#M7" in text
    assert "[ФИО]" in text and "[телефон]" in text and "[email]" in text and "[ИНН]" in text


def test_masking_keeps_numbers_and_dates() -> None:
    text = "Выручка 6378071.45 ₽ за 2025-03, рост 12,5 %, 892127777 строк, период 01.03.2025–31.03.2025"
    assert mask_pii(text) == text


def test_reveal_restores_names_for_ui(clean_db: Path) -> None:
    p = Pseudonymizer.from_clean_db(clean_db)
    # менеджер — «Фамилия И.О.»: без склонения, вставляется в любую фразу (П-5, D-57)
    assert p.reveal("Лидер — client#1, менеджер manager#M7") == f"Лидер — {CLIENT_NAME}, менеджер Тестов П.С."


# --- 3. Лимит расходов: проверка до вызова -------------------------------------------------------


def test_question_limit_blocks_before_call(tmp_path: Path) -> None:
    llm, mock = make_llm(tmp_path)
    huge = "слово " * 300_000  # ~900 тыс. токенов по оценке — больше 5 ₽
    with pytest.raises(BudgetExceeded, match="на вопрос"):
        llm.chat("q1", [{"role": "user", "content": huge}])
    assert mock.calls == []


def test_spent_question_budget_blocks_next_call(tmp_path: Path) -> None:
    llm, mock = make_llm(tmp_path)
    llm.ledger.record(llm.now(), "q1", "deepseek", "x", 4.999)
    with pytest.raises(BudgetExceeded, match="на вопрос"):
        llm.chat("q1", [{"role": "user", "content": "ещё шаг"}])
    llm.chat("q2", [{"role": "user", "content": "другой вопрос"}])  # у другого вопроса свой лимит
    assert len(mock.calls) == 1


def test_day_limit(tmp_path: Path) -> None:
    llm, mock = make_llm(tmp_path)
    for i in range(100):
        llm.ledger.record(llm.now() - dt.timedelta(hours=1), f"old{i}", "deepseek", "x", 4.9999)
    with pytest.raises(BudgetExceeded, match="на сутки"):
        llm.chat("new", [{"role": "user", "content": "вопрос"}])
    assert mock.calls == []


def test_night_limit(tmp_path: Path) -> None:
    at_night = dt.datetime(2026, 11, 13, 3, 0, tzinfo=MSK)
    llm, mock = make_llm(tmp_path, now=at_night)
    # 299.99 ₽ с 22:00 вчерашнего дня — ночной лимит 300 ₽ исчерпан, суточный (500) — нет
    llm.ledger.record(dt.datetime(2026, 11, 12, 23, 0, tzinfo=MSK), "n1", "deepseek", "x", 299.99)
    with pytest.raises(BudgetExceeded, match="на ночь"):
        llm.chat("n2", [{"role": "user", "content": "вопрос"}])
    assert mock.calls == []


def test_night_window() -> None:
    lim = load_config().limits
    assert night_start(dt.datetime(2026, 11, 12, 12, 0, tzinfo=MSK), lim) is None
    assert night_start(dt.datetime(2026, 11, 12, 23, 0, tzinfo=MSK), lim) == dt.datetime(
        2026, 11, 12, 22, 0, tzinfo=MSK
    )
    assert night_start(dt.datetime(2026, 11, 13, 7, 59, tzinfo=MSK), lim) == dt.datetime(
        2026, 11, 12, 22, 0, tzinfo=MSK
    )


def test_spend_recorded_and_journal_has_no_prompt(tmp_path: Path, clean_db: Path) -> None:
    llm, _ = make_llm(tmp_path, clean_db)
    llm.chat("q1", [{"role": "user", "content": f"Сколько купил {CLIENT_NAME}?"}], step="plan")
    assert llm.ledger.spent_question("q1") > 0
    journal = (tmp_path / "journal.jsonl").read_text(encoding="utf-8")
    entry = json.loads(journal)
    assert entry["question_id"] == "q1" and entry["step"] == "plan" and entry["cost_rub"] > 0
    assert "Сколько купил" not in journal and "client#1" not in journal and CLIENT_NAME not in journal


def test_env_overrides_limit_once_without_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#10: разовый лимит на вопрос и потолок на прогон — из окружения; без переменных — как в конфиге."""
    assert load_config().limits.per_question_rub == 5.0 and load_config().limits.per_run_rub is None
    monkeypatch.setenv("KP_LIMIT_PER_QUESTION_RUB", "20")
    monkeypatch.setenv("KP_LIMIT_RUN_RUB", "100")
    lim = load_config().limits
    assert (lim.per_question_rub, lim.per_run_rub) == (20.0, 100.0)


def test_run_ceiling_blocks_before_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KP_LIMIT_RUN_RUB", "10")
    llm, mock = make_llm(tmp_path)
    llm.ledger.record(llm.now() - dt.timedelta(hours=1), "before", "deepseek", "x", 4.0)  # до прогона — не в счёт
    for i in range(3):
        llm.ledger.record(llm.now() + dt.timedelta(seconds=1), f"run{i}", "deepseek", "x", 3.4)
    with pytest.raises(BudgetExceeded, match="на прогон"):
        llm.chat("next", [{"role": "user", "content": "вопрос"}])
    assert mock.calls == []
