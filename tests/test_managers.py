"""D-51: справочник менеджеров — «сейчас работает» по справочнику, кодом; коды вне справочника — отдельно."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from conftest import MANAGER_FIO, make_source
from kp_analyst.agent.loop import MANAGERS_TOOL
from kp_analyst.etl.build import build
from kp_analyst.metrics.managers import list_managers
from test_agent import make_agent, scripted, text, tool_call
from test_plan import PLAN_DICTS


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """M7 работает (Альфа). M8 уволен до конца данных, M9 — увольнение после конца данных (ещё работает).
    MX — в продажах и CRM есть, в справочнике нет."""
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    conn.executemany(
        "INSERT INTO managers VALUES (?,?,?,?,?,?)",
        [
            ("M8", "Уволенный Иван Петрович", "Альфа", "", "2020-01-01", "2024-12-31"),
            ("M9", "Будущий Пётр Иванович", "г. Альфа", "", "2020-01-01", "2025-06-30"),
            ("M10", "Бетов Олег Олегович", "Бета", "", "2020-01-01", ""),
        ],
    )
    conn.execute("INSERT INTO sales_lines VALUES ('Z-1', 1, '2025-02-20', 1, 10, 1, 'шт', 5, 5, 0, 'WX', 2, 'MX')")
    conn.execute("INSERT INTO clients VALUES (9, 'ООО Девятая', '', 'Опт', 'Альфа', 'MX', 'A', '', '2024-01-01', '1')")
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, PLAN_DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out


def test_working_by_directory(db: Path) -> None:
    r = list_managers(filters={"region": "Альфа"})
    assert (r.working, r.fired, r.as_of) == (2, 1, "2025-02-20")
    by = {x["manager"]: x for x in r.rows}
    assert by["manager#M7"]["working"] and by["manager#M9"]["working"]  # увольнение после конца данных
    assert not by["manager#M8"]["working"] and by["manager#M8"]["fire_date"] == "2024-12-31"
    assert by["manager#M7"]["sales_lines"] == 4 and by["manager#M7"]["crm_clients"] == 2
    assert r.not_in_directory == [{"manager": "manager#MX", "sales_lines": 1, "crm_clients": 1}]
    assert "manager#MX" in r.caveats[0]
    assert list_managers(filters={"region": "Бета"}).working == 1
    assert list_managers().working == 3
    assert list_managers(filters={"region": "Гамма"}).outcome == "no_entity"
    assert MANAGER_FIO not in json.dumps(r.payload(), ensure_ascii=False)  # ФИО не уходят


def test_agent_managers_tool(tmp_path: Path, db: Path) -> None:
    agent, mock = make_agent(
        tmp_path,
        db,
        scripted(
            tool_call({"filters": {"region": "Альфа"}}, name=MANAGERS_TOOL),
            text("В Альфе работают 2 менеджера; manager#M8 — увольнение 2024-12-31."),
        ),
    )
    r = agent.ask("Сколько у нас сейчас менеджеров в Альфе?")
    assert r.status == "ok" and r.unverified == []
    assert "работают по справочнику: 2" in r.trace[0]
    payload = json.loads(next(m["content"] for m in mock.calls[-1] if m["role"] == "tool"))
    assert payload["working"] == 2 and MANAGER_FIO not in json.dumps(payload, ensure_ascii=False)
