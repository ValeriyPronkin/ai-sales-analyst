"""D-46: «в данных нет» и «пока не считаю» — разные ответы. Каталог выгрузки (схема без строк) и проверка кодом."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from conftest import CLIENT_NAME
from kp_analyst.agent.loop import _system_prompt, answer_issues, unconfirmed_no_data
from kp_analyst.etl.build import build
from kp_analyst.etl.catalog import describe_sources, load_catalog, parse_doc, render
from test_agent import make_agent, scripted, text, tool_call

DOC = """# Описание

## Таблицы src.db

### items — товары

| Поле | Описание |
|---|---|
| item_id | ID товара |
| grp | Товарная группа |
| ghost | Поле из документации, которого в выгрузке нет |

## target.csv

План по месяцам.
"""


def _export(tmp_path: Path) -> Path:
    d = tmp_path / "export"
    d.mkdir()
    db = d / "src.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE items (item_id INTEGER, grp TEXT, secret_note TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'ЗНАЧЕНИЕ-ИЗ-СТРОКИ', 'тоже значение')")
    conn.commit()
    conn.close()
    (d / "target.csv").write_text("﻿Месяц;Группа;План\n01.2026;ЗНАЧЕНИЕ-ПЛАНА;1,5\n", encoding="utf-8")
    (d / "DATA.md").write_text(DOC, encoding="utf-8")
    return db


def test_parse_doc_titles_and_fields() -> None:
    titles, fields = parse_doc(DOC)
    assert titles["items"] == "товары" and titles["target.csv"] == "План по месяцам."
    assert fields["items"]["grp"] == "Товарная группа"


def test_catalog_is_schema_from_export_not_values(tmp_path: Path) -> None:
    cat = describe_sources([_export(tmp_path)])
    by = {t["table"]: t for t in cat}
    assert [f["name"] for f in by["items"]["fields"]] == ["item_id", "grp", "secret_note"]
    assert "ghost" not in json.dumps(cat)  # описано, но в выгрузке нет — правда за выгрузкой
    assert [f["name"] for f in by["target.csv"]["fields"]] == ["Месяц", "Группа", "План"]  # BOM снят
    text_ = render(cat)
    assert "grp — Товарная группа" in text_ and "target.csv (План по месяцам.)" in text_
    assert "ЗНАЧЕНИЕ" not in text_ and "тоже значение" not in text_  # ни одной строки данных


def test_catalog_reaches_system_prompt(clean_db: Path) -> None:
    cat = load_catalog(clean_db)
    assert cat and all("rowid" not in json.dumps(t) for t in cat)
    prompt = _system_prompt("2025-01", "2025-03")
    assert "Что есть в выгрузке" in prompt and render(cat) in prompt
    assert "пока не считаю" in prompt
    assert CLIENT_NAME not in prompt


def test_old_clean_db_without_catalog(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE build_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    assert load_catalog(db) == [] and load_catalog(tmp_path / "нет.db") == []


def test_build_stores_catalog(tmp_path: Path) -> None:
    out = tmp_path / "clean.db"
    build([_export_with_sales(tmp_path)], out)
    assert {t["table"] for t in load_catalog(out)} >= {"sales_lines", "target.csv"}


def _export_with_sales(tmp_path: Path) -> Path:
    from conftest import make_source

    d = tmp_path / "exp2"
    d.mkdir()
    src = make_source(d / "source.db")
    (d / "target.csv").write_text("Месяц;План\n", encoding="utf-8")
    return src


# --- проверка «в данных нет» --------------------------------------------------------------------


def test_no_data_claim_needs_tool_confirmation() -> None:
    for claim in ("Планов в данных нет.", "Данных о статусе клиента нет.", "В выгрузке нет себестоимости."):
        assert unconfirmed_no_data(claim, []) is not None, claim
        assert unconfirmed_no_data(claim, [{"outcome": "no_entity"}]) is None
        assert unconfirmed_no_data(claim, [{"outcome": "no_rows"}]) is None
    assert unconfirmed_no_data("Выручка 1 300 ₽, дубли исключены.", []) is None
    _bad, prompts, issues = answer_issues("Категорий в данных нет.", [], "Выручка по категориям?", None)
    assert any("пока не считаю" in p for p in prompts) and issues == []  # повтор, но не проблема ответа


def test_agent_rechecks_no_data_claim(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        clean_db,
        scripted(text("Категорий в данных нет."), text("Этот показатель я пока не считаю: поле есть в выгрузке.")),
    )
    r = agent.ask("Выручка по категориям?")
    assert r.status == "ok" and "пока не считаю" in r.answer
    assert len(mock.calls) == 2 and "Что есть в выгрузке" in mock.calls[-1][-1]["content"]


def test_agent_keeps_true_no_data_after_recheck(tmp_path: Path, clean_db: Path) -> None:
    agent, _ = make_agent(tmp_path, clean_db, scripted(text("Себестоимости в выгрузке нет — маржу не посчитать.")))
    r = agent.ask("Какая маржа?")
    assert r.status == "ok" and r.issues == []


def test_no_entity_answer_not_rechecked(tmp_path: Path, clean_db: Path) -> None:
    agent, mock = make_agent(
        tmp_path, clean_db, scripted(tool_call({"filters": {"region": "Омега"}}), text("Региона Омега нет в данных."))
    )
    agent.ask("Выручка в Омеге?")
    assert len(mock.calls) == 2  # вызов инструмента и ответ, без повтора
