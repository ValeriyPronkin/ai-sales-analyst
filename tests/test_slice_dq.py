"""I-14 часть 2 (D-39): оговорки качества данных — по затронутому срезу, а не по всей выгрузке."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from conftest import DICTS, _sale, make_source
from kp_analyst.etl.build import build
from kp_analyst.metrics.query import query


@pytest.fixture
def db(tmp_path: Path) -> Path:
    """Бета (клиент 2): два точных дубля O-2 и строка с неизвестным статусом. Альфа (клиент 1): дата ДД.ММ.ГГГГ.

    Клиент 99 — нет в CRM (регион не определён).
    """
    src = make_source(tmp_path / "source.db")
    conn = sqlite3.connect(src)
    dup = _sale("O-2", 1, "2025-01", 2, 500)
    dmy = ("O-7", 1, "15.01.2025", 1, 10, 1.0, "шт", 70.0, 70.0, 0.0, "WX", 2, "M7")
    conn.executemany(
        f"INSERT INTO sales_lines VALUES ({','.join('?' * 13)})",
        [dup, dup, dmy, _sale("O-8", 1, "2025-01", 2, 40, 77), _sale("O-9", 1, "2025-01", 99, 25)],
    )
    conn.commit()
    conn.close()
    out = tmp_path / "clean.db"
    build([src], out, DICTS)
    return out


def notes(db: Path, **filters: str) -> list[str]:
    return query(filters=filters or None, month_from="2025-01", month_to="2025-01", db=db).passport.caveats


def test_issues_follow_the_slice(db: Path) -> None:
    beta, alpha = notes(db, region="Бета"), notes(db, region="Альфа")
    assert "В срезе: дубли строк выгрузки исключены — 2 строк на 1 000 ₽." in beta
    assert "В срезе: 1 строк на 40 ₽ с неизвестным статусом — в выручку не включены." in beta
    assert not any("дубли" in c or "статусом" in c for c in alpha)  # дубли и статус — у Беты, не у Альфы
    assert "В срезе: 1 строк на 70 ₽ с датой не в ISO — приведены, в расчёте учтены." in alpha
    assert not any("ISO" in c for c in beta)


def test_whole_slice_counts_rows_without_region(db: Path) -> None:
    whole = notes(db)
    assert any(c.startswith("В срезе: 1 строк на 25 ₽ без региона") for c in whole)
    assert any("дубли строк выгрузки исключены — 2 строк" in c for c in whole)
    # в срезе по региону эти продажи нельзя ни учесть, ни исключить — прежняя честная оговорка (D-31)
    assert any("могут относиться к любому региону" in c for c in notes(db, region="Альфа"))


def test_marks_reconcile_with_etl_findings(db: Path) -> None:
    conn = sqlite3.connect(db)
    marked = conn.execute("SELECT SUM(dup_dropped), SUM(dup_amount), SUM(date_dmy) FROM sales").fetchone()
    found = dict(
        conn.execute(
            "SELECT class, SUM(rows) FROM dq_findings WHERE class IN ('duplicate_exact', 'date_format') GROUP BY 1"
        ).fetchall()
    )
    conn.close()
    assert marked == (2, 1000.0, 1) and found == {"duplicate_exact": 2, "date_format": 1}
