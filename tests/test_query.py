from pathlib import Path

import pytest

from kp_analyst.metrics import QueryError, query


def test_revenue_total_and_passport(clean_db: Path) -> None:
    r = query(month_from="2025-02", month_to="2025-02", db=clean_db)
    assert r.outcome == "ok"
    assert r.total == 500  # 300 + пустой статус 200; отмена 9999 не входит
    assert r.lines == 2
    p = r.passport
    assert "1, 2, 3 и пустой" in p.formula
    assert p.params == ["2025-02", "2025-02"]
    assert p.data_coverage == {"month_from": "2025-01", "month_to": "2025-02"}
    assert p.source["exports"][0]["file"] == "source.db"
    assert any("пустым статусом" in c for c in p.caveats)  # 40 % суммы — пустой статус (D-20)


def test_by_client_uses_pseudonyms_and_limit(clean_db: Path) -> None:
    r = query(by=["client"], db=clean_db, limit=1)
    assert r.rows[0] == {"client": "client#1", "revenue": 1300.0, "lines": 2}
    assert r.rows[1]["client"] == "прочие" and r.rows[1]["groups_merged"] == 1
    assert r.total == 2000


def test_passport_sql_reproduces_number(clean_db: Path) -> None:
    import sqlite3

    r = query(filters={"region": "Альфа"}, db=clean_db)
    conn = sqlite3.connect(clean_db)
    revenue, lines = conn.execute(r.passport.sql, r.passport.params).fetchone()
    conn.close()
    assert (revenue, lines) == (r.total, r.lines) == (1300, 2)


def test_three_outcomes(clean_db: Path) -> None:
    assert query(filters={"region": "Омега"}, db=clean_db).outcome == "no_entity"
    empty = query(month_from="2030-01", month_to="2030-03", db=clean_db)
    assert empty.outcome == "no_rows"
    assert any("заканчиваются 2025-02" in c for c in empty.passport.caveats)


def test_unknown_metric_or_dimension_rejected(clean_db: Path) -> None:
    with pytest.raises(QueryError):
        query("margin", db=clean_db)
    with pytest.raises(QueryError):
        query(by=["client_name"], db=clean_db)
    with pytest.raises(QueryError):
        query(month_from="2025-1", db=clean_db)
