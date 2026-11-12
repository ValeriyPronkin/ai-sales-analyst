"""Синтетическая выгрузка с ПДн и собранная из неё clean.db (значения выдуманные, D-11)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from kp_analyst.etl.build import build
from kp_analyst.etl.normalize import Dictionaries, StatusRules, norm_key

RAW_ORDER_ID = "ORD-RAW-777"
CLIENT_NAME = "ИП Фикстурова Анна Петровна"
CLIENT_PHONE = "+7 (912) 345-67-89"
CLIENT_INN = "771234567890"
MANAGER_FIO = "Тестов Пётр Сергеевич"

DICTS = Dictionaries(
    regions={norm_key("Альфа"): "Альфа", norm_key("г. Альфа"): "Альфа", norm_key("Бета"): "Бета"},
    status=StatusRules(frozenset({1, 2, 3}), frozenset({5}), frozenset({9}), empty_is_revenue=True),
)


def _sale(order: str, n: int, month: str, client: int, amount: float, status: Any = 2) -> tuple[Any, ...]:
    return (order, n, f"{month}-10", client, 10, 1.0, "шт", amount, amount, 0.0, "WX", status, "M7")


def make_source(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sales_lines (order_id TEXT, line_no INTEGER, order_date TEXT, client_id INTEGER,
          product_id INTEGER, qty REAL, unit TEXT, price REAL, amount REAL, discount_pct REAL,
          warehouse TEXT, status INTEGER, manager_code TEXT);
        CREATE TABLE clients (client_id INTEGER, client_name TEXT, inn TEXT, channel TEXT, region TEXT,
          manager_code TEXT, segment TEXT, phone TEXT, created_at TEXT, is_active TEXT);
        CREATE TABLE managers (manager_code TEXT, fio TEXT, region TEXT, phone TEXT, hire_date TEXT,
          fire_date TEXT);
        """
    )
    sales = [
        _sale(RAW_ORDER_ID, 1, "2025-01", 1, 1000),
        _sale("O-2", 1, "2025-01", 2, 500),
        _sale("O-3", 1, "2025-02", 1, 300),
        _sale("O-3", 2, "2025-02", 2, 200, None),
        _sale("O-4", 1, "2025-02", 2, 9999, 5),
    ]
    conn.executemany(f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})", sales)
    conn.executemany(
        "INSERT INTO clients VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (1, CLIENT_NAME, CLIENT_INN, "Опт", "г. Альфа", "M7", "A", CLIENT_PHONE, "2024-01-01", "1"),
            (2, "ООО Вторая Фикстура", "7700000000", "Сети", "Бета", "M7", "A", "", "2024-01-01", "1"),
        ],
    )
    conn.execute(
        "INSERT INTO managers VALUES (?,?,?,?,?,?)",
        ("M7", MANAGER_FIO, "Альфа", "+79000000000", "2020-01-01", None),
    )
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def clean_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out = tmp_path / "clean.db"
    build([make_source(tmp_path / "source.db")], out, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    return out
