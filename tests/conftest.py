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
        CREATE TABLE returns (return_id TEXT, return_date TEXT, order_id TEXT, product_id INTEGER, qty REAL,
          amount REAL, reason_code TEXT, comment TEXT);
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
    # Возвраты: Бета 2025-01, Альфа 2025-02, и один — на заказ, которого нет в выгрузке (2025-02)
    conn.executemany(
        "INSERT INTO returns VALUES (?,?,?,?,?,?,?,?)",
        [
            ("R-1", "2025-01-20", "O-2", 10, 1.0, 50.0, "R01", ""),
            ("R-2", "2025-02-05", RAW_ORDER_ID, 10, 1.0, 30.0, "R02", ""),
            ("R-3", "2025-02-07", "ЗК-NOPE", 10, 1.0, 7.0, "R03", "ручной ввод"),
        ],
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


@pytest.fixture
def churn_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Окно «клиент ушёл» (П-21, D-56) — из копии конфига; синтетика короткая, окно задаёт тест."""
    from kp_analyst.etl.normalize import DEFAULT_DICTIONARIES

    def set_window(months: int) -> None:
        text = DEFAULT_DICTIONARIES.read_text(encoding="utf-8")
        cfg = tmp_path / f"dictionaries-{months}.toml"
        cfg.write_text(text.replace("churn_window_months = 3", f"churn_window_months = {months}"), encoding="utf-8")
        monkeypatch.setenv("KP_DICTIONARIES", str(cfg))

    return set_window
