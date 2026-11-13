from pathlib import Path

import pytest

from kp_analyst.metrics import QueryError, query


def test_revenue_total_and_passport(clean_db: Path) -> None:
    r = query(month_from="2025-02", month_to="2025-02", db=clean_db)
    assert r.outcome == "ok"
    assert r.total == 500  # 300 + пустой статус 200; отмена 9999 не входит
    assert r.lines == 2
    p = r.passport
    assert "отгруженные и без статуса" in p.formula and "отменённые" in p.formula
    assert not any(ch.isdigit() for ch in p.formula)  # человеку — названия статусов, не коды
    assert p.params == ["2025-02", "2025-02"]
    assert p.data_coverage == {"month_from": "2025-01", "month_to": "2025-02"}
    assert p.source["exports"][0]["file"] == "source.db"
    assert any("пустым статусом" in c for c in p.caveats)  # 40 % суммы — пустой статус (D-20)


def test_by_client_uses_pseudonyms_and_limit(clean_db: Path) -> None:
    r = query(by=["client"], db=clean_db, limit=1)
    assert r.rows[0] == {
        "client": "client#1",
        "revenue": 1300.0,
        "lines": 2,
        "clients": 1,
        "orders": 2,
        "avg_check": 650.0,  # средний чек: 1300 / 2 заказа (П-14)
        "avg_per_client": 1300.0,
    }
    assert r.rows[1]["client"] == "прочие" and r.rows[1]["groups_merged"] == 1
    assert r.total == 2000


def test_passport_sql_reproduces_number(clean_db: Path) -> None:
    import sqlite3

    r = query(filters={"region": "Альфа"}, db=clean_db)
    conn = sqlite3.connect(clean_db)
    revenue, lines, clients, orders = conn.execute(r.passport.sql, r.passport.params).fetchone()
    conn.close()
    assert (revenue, lines, clients, orders) == (r.total, r.lines, r.clients, r.orders) == (1300, 2, 1, 2)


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


def test_returns_in_same_slice(clean_db: Path) -> None:
    feb = query(month_from="2025-02", month_to="2025-02", db=clean_db).passport.returns
    assert (feb["amount"], feb["count"]) == (37.0, 2)  # без фильтра — все возвраты месяца, и непривязанный тоже
    alpha = query(filters={"region": "Альфа"}, month_from="2025-02", month_to="2025-02", db=clean_db)
    assert (alpha.passport.returns["amount"], alpha.passport.returns["count"]) == (30.0, 1)
    assert any("заказы не из выгрузки: 1 на 7 ₽" in c for c in alpha.passport.caveats)
    beta = query(filters={"region": "Бета"}, db=clean_db).passport.returns
    assert beta["amount"] == 50.0  # регион возврата — через заказ, по дате возврата


def test_region_caveat_does_not_claim_no_effect(tmp_path: Path, clean_db: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(clean_db)
    conn.execute(
        "INSERT INTO dq_findings VALUES "
        "('client_not_in_crm', 'client_id', '7001', '2025-02', 'WX', 's', 3, 26369.0, '')"
    )
    conn.commit()
    conn.close()
    r = query(filters={"region": "Альфа"}, month_from="2025-02", month_to="2025-02", db=clean_db)
    (note,) = [c for c in r.passport.caveats if "CRM" in c]
    assert "могут относиться к любому региону" in note and "до 26 369 ₽" in note
    whole = query(month_from="2025-02", month_to="2025-02", db=clean_db)
    # срез без региона считает строки без региона сам (D-39); находка без строк в него не попадает
    assert not any("CRM" in c for c in whole.passport.caveats)
