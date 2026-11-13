"""I-09: категории и каналы через словари, доля возвратов, клиенты по нескольким определениям (D-49).

Синтетика с известным ответом; значения выдуманные (D-11).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import CLIENT_INN, DICTS, make_source
from kp_analyst.agent.loop import CLIENTS_TOOL
from kp_analyst.etl.build import build
from kp_analyst.etl.normalize import norm_key
from kp_analyst.metrics.clients import count_clients
from kp_analyst.metrics.query import query
from test_agent import make_agent, scripted, text, tool_call

I09_DICTS = replace(
    DICTS,
    categories={norm_key(v): c for c, vs in {"Крупы": ["Крупы", "Крупа"], "Чай": ["Чай"]}.items() for v in vs},
    channels={norm_key(v): c for c, vs in {"Опт": ["Опт", "Оптовики"], "Сети": ["Сети", "KA"]}.items() for v in vs},
    flags={norm_key("1"): True, norm_key("да"): True, norm_key("0"): False, norm_key("нет"): False},
)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.executescript(
        """
        CREATE TABLE products (product_id INTEGER PRIMARY KEY, article TEXT, name TEXT, category TEXT, brand TEXT,
          unit TEXT, weight REAL, pack_qty INTEGER, base_price REAL, is_active INTEGER);
        INSERT INTO products VALUES (10, 'A', 'Гречка', 'Крупа', 'Б', 'шт', 1, 1, 1000, 1);
        INSERT INTO products VALUES (11, 'B', 'Чай чёрный', 'чай', 'Б', 'шт', 1, 1, 100, 1);
        INSERT INTO products VALUES (12, 'C', 'Сухарики', 'Снэки', 'Б', 'шт', 1, 1, 100, 1);
        -- 2025-02: чай у клиента 1, неизвестная категория у клиента 2
        INSERT INTO sales_lines VALUES ('O-5', 1, '2025-02-11', 1, 11, 1, 'шт', 100, 100, 0, 'WX', 2, 'M7');
        INSERT INTO sales_lines VALUES ('O-6', 1, '2025-02-12', 2, 12, 1, 'шт', 50, 50, 0, 'WX', 2, 'M7');
        -- клиенты: третий — дубль ИНН первого, «нет», без покупок; четвёртый — тестовый; пятый — пустой признак
        INSERT INTO clients VALUES (3, 'ООО Копия', '771234567890', 'KA', 'Альфа', 'M7', 'A', '', '2024-01-01', 'нет');
        INSERT INTO clients VALUES (4, 'Тест', '', 'Опт', 'Альфа', 'M7', 'A', '', '2024-01-01', '1');
        INSERT INTO clients VALUES (5, 'ООО Пятая', '7711111111', 'Оптовики', 'Бета', 'M7', 'A', '', '2024-01-01', '');
        INSERT INTO sales_lines VALUES ('T-1', 1, '2025-02-13', 4, 10, 1, 'шт', 70, 70, 0, 'WX', 9, 'M7');
        -- клиент вне CRM покупал в 2025-02
        INSERT INTO sales_lines VALUES ('X-1', 1, '2025-02-14', 77, 10, 1, 'шт', 10, 10, 0, 'WX', 2, 'M7');
        """
    )
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, I09_DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_category_and_channel_normalized(db: Path) -> None:
    r = query("revenue", by=["category"])
    assert {x["category"]: x["revenue"] for x in r.rows} == {"Крупы": 2010.0, "Чай": 100.0, "не определена": 50.0}
    ch = query("revenue", by=["channel"], month_from="2025-02", month_to="2025-02")
    assert {x["channel"]: x["revenue"] for x in ch.rows} == {"Сети": 250.0, "Опт": 400.0, "не определён": 10.0}
    conn = sqlite3.connect(db)
    found = conn.execute(
        "SELECT field, value, rows, note FROM dq_findings WHERE class = 'unknown_value' ORDER BY field"
    ).fetchall()
    conn.close()
    assert ("products.category", "Снэки", 1, "похожего в словаре нет") in found


def test_inn_not_copied_only_key(db: Path) -> None:
    conn = sqlite3.connect(db)
    dump = "\n".join(conn.iterdump())
    keys = conn.execute("SELECT client_id, inn_key IS NOT NULL FROM clients ORDER BY 1").fetchall()
    conn.close()
    assert CLIENT_INN not in dump
    assert keys == [(1, 1), (2, 1), (3, 1), (4, 0), (5, 1)]


def test_returns_share_and_category_by_product(db: Path) -> None:
    r = query("revenue", month_from="2025-01", month_to="2025-01")
    assert r.passport.returns["amount"] == 50.0 and r.passport.returns["pct_of_revenue"] == round(50 / 1500 * 100, 2)
    assert r.passport.returns["by_reason"] == [{"code": "R01", "count": 1, "amount": 50.0}]
    tea = query("revenue", filters={"category": "Чай"}, month_from="2025-01", month_to="2025-02")
    assert tea.passport.returns["amount"] == 0.0  # возвраты — товар 10 (крупы), не чай


def test_clients_by_definitions(db: Path) -> None:
    r = count_clients(windows=[1, 2])
    assert r.crm == {
        "cards": 4,  # тестовый исключён
        "active": 2,
        "inactive": 1,
        "unspecified": 1,
        "flag_spellings": 3,  # «1», «нет», пусто
        "inn_with_several_cards": 1,
        "test_clients_excluded": 1,
    }
    w1, w2 = r.windows
    assert (w1["month_from"], w1["buyers_in_crm"], w1["buyers_unique_inn"], w1["buyers_not_in_crm"]) == (
        "2025-02",
        2,
        2,
        1,
    )
    assert (w2["month_from"], w2["buyers_in_crm"]) == ("2025-01", 2)
    assert r.mismatch == {"months": 1, "active_in_crm_without_purchases": 0, "inactive_in_crm_with_purchases": 0}
    assert any("3 способами" in c for c in r.caveats) and any("1 ИНН" in c for c in r.caveats)
    beta = count_clients(filters={"region": "Бета"})
    assert beta.crm["cards"] == 2 and beta.windows[0]["buyers_not_in_crm"] is None
    assert count_clients(filters={"region": "Гамма"}).outcome == "no_entity"


def test_agent_clients_tool(tmp_path: Path, db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        db,
        scripted(tool_call({}, name=CLIENTS_TOOL), text("По признаку CRM активных — 2; покупали за 3 месяца — 2.")),
    )
    r = agent.ask("Сколько у нас активных клиентов?")
    assert r.status == "ok" and r.unverified == []
    assert r.answer.startswith("Понял как: все регионы") and "число клиентов" in r.answer.splitlines()[0]
    payload = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert payload["crm"]["active"] == 2 and CLIENT_INN not in json.dumps(payload)
