"""I-02: детектор масштаба цены. Мутатор подкидывает ×100 / ×1000 в случайный склад и даты (D-11, D-34)."""

from __future__ import annotations

import datetime as dt
import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import DICTS
from kp_analyst.etl.build import build
from kp_analyst.metrics import query

WAREHOUSES = ["WA", "WB", "WC"]
DAYS = 40
START = dt.date(2025, 3, 1)


def make_export(path: Path, seed: int) -> list[tuple[Any, ...]]:
    """Синтетическая выгрузка: 3 склада × 40 дней, товары в «шт», «уп» и «г» (цена за грамм)."""
    rnd = random.Random(seed)
    products = [(pid, "шт", round(rnd.uniform(50, 900), 2)) for pid in range(1, 16)]
    products.append((16, "кг", 1200.0))  # продаётся в граммах: цена за грамм ≈ 1,2
    lines: list[tuple[Any, ...]] = []
    for d in range(DAYS):
        date = (START + dt.timedelta(days=d)).isoformat()
        for wh in WAREHOUSES:
            for n in range(rnd.randint(8, 14)):
                pid, unit, base = rnd.choice(products)
                if pid == 16:
                    unit, price, qty = "г", round(base / 1000 * rnd.uniform(0.9, 1.0), 4), rnd.randint(200, 3000)
                elif rnd.random() < 0.15:
                    unit, price, qty = "уп", round(base * 12 * rnd.uniform(0.85, 1.0), 2), rnd.randint(1, 5)
                else:
                    price, qty = round(base * rnd.uniform(0.85, 1.0), 2), rnd.randint(1, 20)
                lines.append(
                    (f"{wh}-{d}-{n}", 1, date, 1, pid, qty, unit, price, round(price * qty, 2), 0, wh, 2, "M7")
                )
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sales_lines (order_id TEXT, line_no INTEGER, order_date TEXT, client_id INTEGER,
          product_id INTEGER, qty REAL, unit TEXT, price REAL, amount REAL, discount_pct REAL,
          warehouse TEXT, status INTEGER, manager_code TEXT);
        CREATE TABLE clients (client_id INTEGER, client_name TEXT, inn TEXT, channel TEXT, region TEXT,
          manager_code TEXT, segment TEXT, phone TEXT, created_at TEXT, is_active TEXT);
        CREATE TABLE products (product_id INTEGER, article TEXT, name TEXT, category TEXT, brand TEXT, unit TEXT,
          weight REAL, pack_qty INTEGER, base_price REAL, is_active INTEGER);
        """
    )
    conn.executemany(f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})", lines)
    conn.execute("INSERT INTO clients VALUES (1, 'ООО Ромашка', '', 'Опт', 'Альфа', 'M7', 'A', '', '2024-01-01', '1')")
    conn.executemany(
        "INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(pid, f"A{pid}", f"Товар {pid}", "К", "Б", unit, 1.0, 1, base, 1) for pid, unit, base in products],
    )
    conn.commit()
    conn.close()
    return lines


def mutate(
    path: Path, rnd: random.Random, factor: int, share: float = 1.0, amount_too: bool = True
) -> tuple[str, set[str], int]:
    """Мутатор: случайный склад, 1–6 дней подряд; цена (и сумма) × factor у доли строк этих дней."""
    wh = rnd.choice(WAREHOUSES)
    first = rnd.randint(0, DAYS - 6)
    dates = [(START + dt.timedelta(days=first + i)).isoformat() for i in range(rnd.randint(1, 6))]
    conn = sqlite3.connect(path)
    rows = conn.execute(
        f"SELECT rowid FROM sales_lines WHERE warehouse = ? AND order_date IN ({','.join('?' * len(dates))})",
        [wh, *dates],
    ).fetchall()
    hit = [r[0] for r in rows if rnd.random() < share]
    for rowid in hit:
        if amount_too:
            conn.execute(
                "UPDATE sales_lines SET price = price * ?, amount = amount * ? WHERE rowid = ?", (factor, factor, rowid)
            )
        else:
            conn.execute("UPDATE sales_lines SET price = price * ? WHERE rowid = ?", (factor, rowid))
    conn.commit()
    conn.close()
    return wh, set(dates), len(hit)


def revenue(db: Path) -> float:
    conn = sqlite3.connect(db)
    total = conn.execute("SELECT SUM(amount) FROM sales WHERE in_revenue = 1").fetchone()[0]
    conn.close()
    return float(total)


def findings(db: Path, cls: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT warehouse, note, rows, value FROM dq_findings WHERE class = ?", (cls,)).fetchall()
    conn.close()
    return rows


@pytest.mark.parametrize("seed", range(6), ids=lambda s: f"seed={s}")
@pytest.mark.parametrize("factor", [100, 1000])
def test_mutated_scale_found_and_fixed(tmp_path: Path, seed: int, factor: int) -> None:
    src = tmp_path / "src.db"
    make_export(src, seed)
    build([src], tmp_path / "clean_ref.db", DICTS)
    reference = revenue(tmp_path / "clean_ref.db")

    wh, dates, n = mutate(src, random.Random(1000 + seed), factor)
    build([src], tmp_path / "clean.db", DICTS)

    found = findings(tmp_path / "clean.db", "scale_fixed")
    assert {f[0] for f in found} == {wh}
    assert {f[1] for f in found} == dates  # найдено ровно то, что подкинули, — без знания склада и дат
    assert sum(f[2] for f in found) == n
    assert {f[3] for f in found} == {f"×1/{factor}"}
    assert revenue(tmp_path / "clean.db") == pytest.approx(reference, rel=1e-9)  # суммы вернулись к норме
    assert findings(tmp_path / "clean_ref.db", "scale_fixed") == []  # без мутации — ни одной ложной находки


def test_unstable_scale_is_flagged_not_fixed(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 7)
    rnd = random.Random(7)
    # половина строк дня ×100, вторая — нет: устойчивого отношения нет → не исправляем, помечаем
    wh, dates, _n = mutate(src, rnd, 100, share=0.6)
    build([src], tmp_path / "clean.db", DICTS)
    assert findings(tmp_path / "clean.db", "scale_fixed") == []
    suspect = findings(tmp_path / "clean.db", "scale_suspect")
    assert suspect and {f[0] for f in suspect} == {wh} and {f[1] for f in suspect} <= dates

    r = query(filters={"warehouse": wh}, db=tmp_path / "clean.db")
    assert any(
        c.startswith("Подозрение на масштаб цены") and "итог может быть завышен" in c for c in r.passport.caveats
    )


def test_price_only_scaled_keeps_amount(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 11)
    build([src], tmp_path / "clean_ref.db", DICTS)
    _wh, _dates, n = mutate(src, random.Random(11), 100, amount_too=False)
    build([src], tmp_path / "clean.db", DICTS)
    assert sum(f[2] for f in findings(tmp_path / "clean.db", "scale_fixed")) == n
    assert revenue(tmp_path / "clean.db") == pytest.approx(revenue(tmp_path / "clean_ref.db"), rel=1e-9)


def test_passport_says_number_was_corrected(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 3)
    wh, dates, n = mutate(src, random.Random(3), 100)
    build([src], tmp_path / "clean.db", DICTS)
    month = min(dates)[:7]
    r = query(filters={"warehouse": wh}, month_from=month, month_to=max(dates)[:7], db=tmp_path / "clean.db")
    (note,) = [c for c in r.passport.caveats if c.startswith("Исправлен масштаб")]
    assert f"{n} строк, склад {wh}" in note and "×1/100" in note
    other = next(w for w in WAREHOUSES if w != wh)
    r2 = query(filters={"warehouse": other}, month_from=month, month_to=month, db=tmp_path / "clean.db")
    assert not any("масштаб" in c for c in r2.passport.caveats)  # поправка видна только в том срезе, где она есть


def test_agent_must_mention_scale_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Число исправлено детектором → в ответе об этом сказано; не сказано — повтор, затем unverified."""
    import json

    from test_agent import make_agent, scripted, text, tool_call

    src = tmp_path / "src.db"
    make_export(src, 5)
    wh, dates, _n = mutate(src, random.Random(5), 1000)
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(db))
    month = min(dates)[:7]
    args = {"filters": {"warehouse": wh}, "month_from": month, "month_to": month}
    total = query(filters={"warehouse": wh}, month_from=month, month_to=month, db=db).total
    num = f"{total:,.2f}".replace(",", " ").replace(".", ",")

    agent, mock = make_agent(tmp_path, db, scripted(tool_call(args), text(f"Выручка — {num} ₽.")))
    r = agent.ask(f"Выручка склада {wh}?")
    assert r.status == "unverified" and "масштаб" in r.issues[0]
    assert "поправка масштаба" in json.dumps(mock.calls[-1], ensure_ascii=False)

    agent, _ = make_agent(
        tmp_path, db, scripted(tool_call(args), text(f"Выручка — {num} ₽; часть цен исправлена: был сбой масштаба."))
    )
    assert agent.ask(f"Выручка склада {wh}?").status == "ok"


def test_demo_mock_retells_scale_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Демо-mock (смоук, демо без ключа) пересказывает поправку масштаба — иначе /ask на mock даёт unverified."""
    from kp_analyst.agent.loop import build_agent

    src = tmp_path / "src.db"
    make_export(src, 7)
    mutate(src, random.Random(7), 100)
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(db))
    r = build_agent("mock").ask("Какая выручка?")
    assert r.status == "ok", r.issues
    assert "Исправлен масштаб" in r.answer


@pytest.mark.parametrize("seed", range(3), ids=lambda s: f"seed={s}")
def test_scale_caveat_names_cities_via_warehouse(tmp_path: Path, seed: int) -> None:
    """D-51: сбой масштаба склада — по городам (склад → клиент → регион); в срезе по городу — и «вне среза»."""
    src = tmp_path / "src.db"
    make_export(src, seed)
    conn = sqlite3.connect(src)
    conn.execute("INSERT INTO clients VALUES (2, 'ООО Бета', '', 'Опт', 'Бета', 'M7', 'A', '', '2024-01-01', '1')")
    conn.execute("UPDATE sales_lines SET client_id = 2 WHERE CAST(substr(order_id, -1) AS INTEGER) % 2 = 0")
    conn.commit()
    conn.close()
    _wh, _dates, _n = mutate(src, random.Random(1000 + seed), 100)
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    c = sqlite3.connect(db)
    expected = dict(
        c.execute(
            "SELECT region, COUNT(*) FROM sales WHERE scale_note IS NOT NULL AND in_revenue = 1 GROUP BY region"
        ).fetchall()
    )
    c.close()
    assert set(expected) == {"Альфа", "Бета"}
    note = next(x for x in query(db=db).passport.caveats if x.startswith("Исправлен масштаб"))
    assert f"Альфа — {expected['Альфа']} строк" in note and f"Бета — {expected['Бета']} строк" in note
    alpha = next(x for x in query(filters={"region": "Альфа"}, db=db).passport.caveats if "масштаб" in x)
    assert f"тот же сбой вне среза: Бета — {expected['Бета']} строк" in alpha
