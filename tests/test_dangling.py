"""I-05: незнакомые и висячие значения. Мутатор добавляет новое написание города, неизвестный и пустой код
менеджера в случайный склад и день (D-7, D-11) → в отчёте с долей выручки и подсказкой."""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import DICTS
from kp_analyst.detectors.dangling import suggest
from kp_analyst.etl.build import build
from kp_analyst.etl.dq_report import report
from kp_analyst.etl.normalize import norm_key
from test_gaps import day
from test_scale import DAYS, WAREHOUSES, make_export

CITY = "Альфа"


def run(db: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(db)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def count(db: Path, sql: str, params: tuple[Any, ...] = ()) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def export(path: Path, seed: int) -> None:
    make_export(path, seed)
    run(path, "CREATE TABLE managers (manager_code TEXT, fio TEXT, region TEXT, hire_date TEXT, fire_date TEXT)")
    run(path, "INSERT INTO managers VALUES ('M7', 'Тестов Т.Т.', ?, '2024-01-01', NULL)", (CITY,))


def typo(rnd: random.Random, word: str) -> str:
    """Новое написание: буква удвоена, пропущена или две соседние переставлены; плюс случайный регистр и «г.»."""
    i = rnd.randrange(1, len(word) - 1)
    kind = rnd.choice(["double", "drop", "swap"])
    out = {"double": word[:i] + word[i] + word[i:], "drop": word[:i] + word[i + 1 :]}.get(
        kind, word[:i] + word[i + 1] + word[i] + word[i + 2 :]
    )
    out = out.upper() if rnd.random() < 0.5 else out
    return f"г. {out}" if rnd.random() < 0.5 else out


def rows_of(db: Path, rnd: random.Random) -> tuple[str, str]:
    return rnd.choice(WAREHOUSES), day(rnd.randrange(DAYS))


@pytest.mark.parametrize("seed", range(8), ids=lambda s: f"seed={s}")
def test_mutated_spelling_and_codes_in_report(tmp_path: Path, seed: int) -> None:
    rnd = random.Random(seed)
    src = tmp_path / "src.db"
    export(src, seed)
    spelling = typo(rnd, CITY)
    assert norm_key(spelling) not in DICTS.regions
    run(src, "INSERT INTO clients VALUES (2, 'ООО Новая', '', 'Опт', ?, 'M7', 'A', '', '2024-01-01', '1')", (spelling,))
    (wh1, d1), (wh2, d2), (wh3, d3) = rows_of(src, rnd), rows_of(src, rnd), rows_of(src, rnd)
    run(src, "UPDATE sales_lines SET client_id = 2 WHERE warehouse = ? AND order_date = ?", (wh1, d1))
    code = f"Q{rnd.randrange(100, 999)}"
    run(src, "UPDATE sales_lines SET manager_code = ? WHERE warehouse = ? AND order_date = ?", (code, wh2, d2))
    run(src, "UPDATE sales_lines SET manager_code = '' WHERE warehouse = ? AND order_date = ?", (wh3, d3))

    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    items = {(i.cls, i.value): i for i in report(out)}
    total = count(out, "SELECT SUM(amount) FROM sales WHERE in_revenue = 1")

    city = items[("unknown_value", spelling)]
    assert city.rows == count(out, "SELECT COUNT(*) FROM sales WHERE client_id = 2")
    assert city.hint.endswith(f"похоже на: {CITY}")
    assert city.share_pct == pytest.approx(city.amount / total * 100, abs=1e-3)

    bad = items[("unknown_code", code)]
    assert bad.rows == count(out, "SELECT COUNT(*) FROM sales WHERE manager_code = ?", (code,))
    empty = items[("empty_code", "")]
    assert empty.rows == count(out, "SELECT COUNT(*) FROM sales WHERE manager_code = ''")


def test_clean_export_has_nothing_to_report(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    export(src, 1)
    build([src], tmp_path / "clean.db", DICTS)
    assert report(tmp_path / "clean.db") == []


def test_unknown_code_in_crm_gets_region_hint(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    export(src, 2)
    run(src, "UPDATE clients SET manager_code = 'Z9'")
    build([src], tmp_path / "clean.db", DICTS)
    crm = [i for i in report(tmp_path / "clean.db") if i.field == "clients.manager_code"]
    assert [(i.value, i.rows, i.hint) for i in crm] == [
        ("Z9", 1, f"нет в справочнике менеджеров; клиенты кода в CRM: {CITY}")
    ]


def test_without_managers_directory_codes_are_not_flagged(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 3)  # кусок без справочника менеджеров (D-21) — коды не с чем сверять
    build([src], tmp_path / "clean.db", DICTS)
    assert [i for i in report(tmp_path / "clean.db") if i.cls == "unknown_code"] == []


@pytest.mark.parametrize(
    ("raw", "hint"),
    [("Альфаа", "Альфа"), ("АЛЬФ", "Альфа"), ("г.Альфя", "Альфа"), ("Бетта", "Бета"), ("Омега", None), ("", None)],
)
def test_suggest(raw: str, hint: str | None) -> None:
    assert suggest(raw, DICTS.regions) == hint
