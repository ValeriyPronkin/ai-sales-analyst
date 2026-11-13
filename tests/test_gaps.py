"""I-03: детектор пропусков в данных. Мутатор вырезает случайный склад на случайные дни (D-11, D-35)."""

from __future__ import annotations

import datetime as dt
import json
import random
import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS
from kp_analyst.etl.build import build
from kp_analyst.metrics import query
from test_scale import DAYS, START, WAREHOUSES, make_export


def drop_days(path: Path, warehouses: list[str], dates: list[str]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        f"DELETE FROM sales_lines WHERE warehouse IN ({','.join('?' * len(warehouses))}) "
        f"AND order_date IN ({','.join('?' * len(dates))})",
        [*warehouses, *dates],
    )
    conn.commit()
    conn.close()


def day(i: int) -> str:
    return (START + dt.timedelta(days=i)).isoformat()


def gaps(db: Path) -> set[tuple[str, str]]:
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT DISTINCT warehouse, value FROM dq_findings WHERE class = 'data_gap'").fetchall()
    conn.close()
    return set(rows)


def mutate(path: Path, rnd: random.Random) -> tuple[str, list[str]]:
    """Мутатор: случайный склад, 2–6 дней подряд где угодно в выгрузке — ни одной строки."""
    wh = rnd.choice(WAREHOUSES)
    n = rnd.randint(2, 6)
    first = rnd.randint(0, DAYS - n)
    dates = [day(first + i) for i in range(n)]
    drop_days(path, [wh], dates)
    return wh, dates


@pytest.mark.parametrize("seed", range(10), ids=lambda s: f"seed={s}")
def test_mutated_gap_found_with_exact_dates(tmp_path: Path, seed: int) -> None:
    src = tmp_path / "src.db"
    make_export(src, seed)
    wh, dates = mutate(src, random.Random(seed))
    report = build([src], tmp_path / "clean.db", DICTS)
    assert gaps(tmp_path / "clean.db") == {(wh, f"{dates[0]}..{dates[-1]}")}
    assert report.gaps == [(wh, f"{dates[0]}..{dates[-1]}", len(dates))]


def test_clean_export_has_no_gaps(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 1)
    build([src], tmp_path / "clean.db", DICTS)
    assert gaps(tmp_path / "clean.db") == set()


def test_weekly_day_off_is_not_a_gap(tmp_path: Path) -> None:
    """Склад не работает по одному дню недели — это выходной, а не пропуск; пропуск вокруг выходного — один."""
    src = tmp_path / "src.db"
    make_export(src, 2)
    off = [day(i) for i in range(DAYS) if (START + dt.timedelta(days=i)).weekday() == 6]
    drop_days(src, ["WB"], off)
    build([src], tmp_path / "clean.db", DICTS)
    assert gaps(tmp_path / "clean.db") == set()
    # сб + (вс — выходной) + пн: пропуск — это сб..пн, выходной внутри его не рвёт
    sat = next(i for i in range(7, DAYS) if (START + dt.timedelta(days=i)).weekday() == 5)
    drop_days(src, ["WB"], [day(sat), day(sat + 2)])
    build([src], tmp_path / "clean.db", DICTS)
    assert gaps(tmp_path / "clean.db") == {("WB", f"{day(sat)}..{day(sat + 2)}")}


def test_common_holiday_is_not_a_gap(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 3)
    drop_days(src, WAREHOUSES, [day(10), day(11), day(12)])
    build([src], tmp_path / "clean.db", DICTS)
    assert gaps(tmp_path / "clean.db") == set()


def test_single_missing_day_is_not_a_gap(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 4)
    drop_days(src, ["WA"], [day(20)])
    build([src], tmp_path / "clean.db", DICTS)
    assert gaps(tmp_path / "clean.db") == set()


def test_gap_does_not_change_numbers(tmp_path: Path) -> None:
    """Исправлять нечего: итог с пропуском = итог выгрузки без вырезанных строк (ничего не досчитано)."""
    src = tmp_path / "src.db"
    make_export(src, 5)
    mutate(src, random.Random(5))
    build([src], tmp_path / "clean.db", DICTS)
    conn = sqlite3.connect(src)
    expected = conn.execute("SELECT SUM(amount) FROM sales_lines").fetchone()[0]
    conn.close()
    assert query(db=tmp_path / "clean.db").total == pytest.approx(expected, abs=0.01)


def test_passport_names_gap_only_where_it_matters(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    make_export(src, 6)
    wh, dates = mutate(src, random.Random(6))
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    month = dates[0][:7]
    r = query(filters={"warehouse": wh}, month_from=month, month_to=month, db=db)
    (note,) = [c for c in r.passport.caveats if c.startswith("Пропуск в данных")]
    a, b = dt.date.fromisoformat(dates[0]), dt.date.fromisoformat(dates[-1])
    assert f"склад {wh}" in note and f"{a:%d.%m}–{b:%d.%m.%Y}" in note and f"({len(dates)} рабочих" in note
    other = next(w for w in WAREHOUSES if w != wh)
    r2 = query(filters={"warehouse": other}, month_from=month, month_to=month, db=db)
    assert not any("Пропуск" in c for c in r2.passport.caveats)  # другой склад пропуск не задевает
    assert any("Пропуск" in c for c in query(month_from=month, month_to=month, db=db).passport.caveats)


def test_agent_must_mention_gap_with_dates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """В срезе пропуск → ответ называет его и даты; не назвал (или без дат) — повтор, затем unverified."""
    from test_agent import make_agent, scripted, text, tool_call

    src = tmp_path / "src.db"
    make_export(src, 8)
    drop_days(src, ["WC"], [day(i) for i in range(3, 9)])
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(db))
    month = day(3)[:7]
    args = {"filters": {"warehouse": "WC"}, "month_from": month, "month_to": month}
    total = query(filters={"warehouse": "WC"}, month_from=month, month_to=month, db=db).total
    num = f"{total:,.2f}".replace(",", " ").replace(".", ",")
    a, b = START + dt.timedelta(days=3), START + dt.timedelta(days=8)

    for answer in (f"Выручка — {num} ₽.", f"Выручка — {num} ₽; в данных есть пропуск."):
        agent, mock = make_agent(tmp_path, db, scripted(tool_call(args), text(answer)))
        r = agent.ask("Выручка склада WC?")
        assert r.status == "unverified" and "пропуске" in r.issues[0], answer
        assert "пропуск в данных" in json.dumps(mock.calls[-1], ensure_ascii=False)

    good = f"Выручка — {num} ₽. Склад не выгрузил продажи с {a.day} по {b.day} марта — итог занижен."
    agent, _ = make_agent(tmp_path, db, scripted(tool_call(args), text(good)))
    r = agent.ask("Выручка склада WC?")
    assert r.status == "ok", (r.issues, r.unverified)


def test_gap_estimate_is_computed_by_code(tmp_path: Path) -> None:
    """Оценка пропуска (D-36): средняя за рабочий день склада с данными × пропущенные дни; помечена «оценка»."""
    src = tmp_path / "src.db"
    make_export(src, 9)
    drop_days(src, ["WB"], [day(i) for i in range(5, 9)])  # 4 дня марта
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    month = day(5)[:7]
    r = query(month_from=month, month_to=month, db=db)
    (est,) = r.passport.estimates
    conn = sqlite3.connect(src)
    rev_wb, days_wb = conn.execute(
        "SELECT SUM(amount), COUNT(DISTINCT order_date) FROM sales_lines WHERE warehouse = 'WB' AND order_date LIKE ?",
        (f"{month}%",),
    ).fetchone()
    conn.close()
    assert est["label"] == "оценка, не факт" and est["formula"]
    assert (est["warehouse"], est["missing_days"], est["days_with_data"]) == ("WB", 4, days_wb)
    assert est["estimate_missing"] == pytest.approx(rev_wb / days_wb * 4, abs=0.01)
    assert est["estimate_month_full"] == pytest.approx(r.total + est["estimate_missing"], abs=0.01)
    (note,) = [c for c in r.passport.caveats if c.startswith("Пропуск")]
    assert "Оценка, не факт" in note
    # в срезе по другому складу оценки нет
    assert query(filters={"warehouse": "WA"}, month_from=month, month_to=month, db=db).passport.estimates == []


def test_estimate_must_be_called_estimate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Число-оценку модель берёт из инструмента и называет оценкой; как факт — повтор, затем unverified."""
    from test_agent import make_agent, scripted, text, tool_call

    src = tmp_path / "src.db"
    make_export(src, 10)
    drop_days(src, ["WC"], [day(i) for i in range(3, 9)])
    db = tmp_path / "clean.db"
    build([src], db, DICTS)
    monkeypatch.setenv("KP_CLEAN_DB", str(db))
    month = day(3)[:7]
    args = {"month_from": month, "month_to": month}
    (est,) = query(month_from=month, month_to=month, db=db).passport.estimates
    full = f"{est['estimate_month_full']:,.0f}".replace(",", " ")
    a, b = START + dt.timedelta(days=3), START + dt.timedelta(days=8)
    gap = f"Склад WC не выгрузил продажи с {a.day} по {b.day} марта."

    agent, mock = make_agent(tmp_path, db, scripted(tool_call(args), text(f"{gap} Полный месяц — {full} ₽.")))
    r = agent.ask("Выручка за март 2025?")
    assert r.status == "unverified" and r.issues == ["оценка названа как факт"]
    assert "оценка инструмента" in json.dumps(mock.calls[-1], ensure_ascii=False)

    agent, _ = make_agent(tmp_path, db, scripted(tool_call(args), text(f"{gap} Полный месяц по оценке ≈ {full} ₽.")))
    r = agent.ask("Выручка за март 2025?")
    assert r.status == "ok", (r.issues, r.unverified)
