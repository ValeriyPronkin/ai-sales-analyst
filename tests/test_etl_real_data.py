"""Сверка clean.db с независимым SQL по источнику заказчика (S2: «выручка города за месяц = ручной SQL»).

Независимый SQL не использует код ETL: дедуп через DISTINCT, дату — через substr, регион — через
варианты написания из того же конфига-словаря. Совпасть должны все пары «месяц × регион».
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kp_analyst.detectors.scale import FIXED_PREFIX
from kp_analyst.etl.build import DEFAULT_SOURCE, UNKNOWN_REGION, build, open_source_ro
from kp_analyst.etl.normalize import load_dictionaries

pytestmark = pytest.mark.skipif(not DEFAULT_SOURCE.exists(), reason="нет выгрузки task/data/sales.db")


def test_revenue_by_month_region_matches_independent_sql(tmp_path: Path) -> None:
    dicts = load_dictionaries()
    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, dicts)

    src = open_source_ro(DEFAULT_SOURCE)
    raw_regions = [r[0] for r in src.execute("SELECT DISTINCT region FROM clients WHERE region IS NOT NULL")]
    mapping = {raw: dicts.region(raw) for raw in raw_regions}
    statuses = sorted(dicts.status.shipped)
    expected: dict[tuple[str, str], float] = {}
    sql = f"""
        WITH d AS (SELECT DISTINCT order_id, line_no, order_date, client_id, product_id, qty, unit, price,
                          amount, discount_pct, warehouse, status, manager_code FROM sales_lines)
        SELECT CASE WHEN order_date LIKE '__.__.____'
                    THEN substr(order_date, 7, 4) || '-' || substr(order_date, 4, 2)
                    ELSE substr(order_date, 1, 7) END AS m,
               c.region, SUM(d.amount)
        FROM d LEFT JOIN clients c USING (client_id)
        WHERE d.status IS NULL OR d.status IN ({",".join("?" * len(statuses))})
        GROUP BY 1, 2
    """
    for month, raw_region, amount in src.execute(sql, statuses):
        region = mapping.get(raw_region) or "не определён"
        expected[(month, region)] = expected.get((month, region), 0.0) + amount
    src.close()

    conn = sqlite3.connect(out)
    # Строки, где детектор исправил масштаб (I-02), сравниваем в исходном масштабе: × множитель обратно.
    # Так проверяется, что всё остальное совпадает с источником, а детектор не тронул ничего лишнего.
    restored_sql = f"""
        SELECT month, COALESCE(region, '{UNKNOWN_REGION}'),
               SUM(CASE WHEN scale_note LIKE '{FIXED_PREFIX} ×1/%'
                        THEN amount * CAST(substr(scale_note, instr(scale_note, '/') + 1) AS REAL)
                        ELSE amount END)
        FROM sales WHERE in_revenue = 1 GROUP BY 1, 2
    """
    actual = {(m, r): v for m, r, v in conn.execute(restored_sql)}
    conn.close()
    assert actual.keys() == expected.keys()
    for key, value in expected.items():
        assert actual[key] == pytest.approx(value, abs=0.01), key


def test_scale_fix_matches_independent_references(tmp_path: Path) -> None:
    """После поправки масштаба итоги совпадают с эталонами, посчитанными не нами (eval/open.md O-03) и человеком.

    Тест не знает склада и дат сбоя — он сверяет только итоги.
    """
    from kp_analyst.metrics import query

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    jan_oct = query(month_from="2026-01", month_to="2026-10", db=out).total
    assert jan_oct == pytest.approx(318_610_842, abs=1)  # O-03: 318,6 млн; без поправки было бы ~575 млн
    kazan_feb = query(filters={"region": "Казань"}, month_from="2026-02", month_to="2026-02", db=out)
    assert kazan_feb.total == pytest.approx(7_360_000, rel=0.002)  # ≈7,36 млн (человек, 12.11); было 177 млн
    assert any(c.startswith("Исправлен масштаб") for c in kazan_feb.passport.caveats)


def test_gap_found_on_real_export(tmp_path: Path) -> None:
    """I-03: пропуск Уфы 04–09.08.2025 (eval п.8, человек) найден, назван в паспорте; других пропусков нет.

    Детектор не знает ни склада, ни дат — тест сверяет его находку с эталоном.
    """
    from kp_analyst.metrics import query

    out = tmp_path / "clean.db"
    report = build([DEFAULT_SOURCE], out, load_dictionaries())
    assert [(span, days) for _wh, span, days in report.gaps] == [("2025-08-04..2025-08-09", 6)]
    ufa = query(filters={"region": "Уфа"}, month_from="2025-08", month_to="2025-08", db=out)
    assert any(c.startswith("Пропуск в данных") and "04.08–09.08.2025" in c for c in ufa.passport.caveats)
    ufa_sep = query(filters={"region": "Уфа"}, month_from="2025-09", month_to="2025-09", db=out)
    assert not any(c.startswith("Пропуск") for c in ufa_sep.passport.caveats)


def test_gap_estimate_matches_o13(tmp_path: Path) -> None:
    """O-13: август 148,8 тыс./день (20 дней) против июля 132,5 тыс./день (27 дней), +12 %; полный август ≈3,87 млн."""
    from kp_analyst.metrics import query

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    r = query(filters={"region": "Уфа"}, month_from="2025-07", month_to="2025-08", by=["month"], db=out)
    jul, aug = r.rows
    assert (jul["days_with_data"], aug["days_with_data"]) == (27, 20)
    assert jul["per_day"] == pytest.approx(132_500, abs=50) and aug["per_day"] == pytest.approx(148_800, abs=50)
    assert aug["per_day_change_pct"] == pytest.approx(12, abs=0.5)
    (est,) = r.passport.estimates
    assert est["month"] == "2025-08" and est["missing_days"] == 6
    assert est["estimate_month_full"] == pytest.approx(3_870_000, abs=5_000)


def test_o08_numbers_by_code(tmp_path: Path) -> None:
    """O-08 без модели: 6,05 → 4,32 млн в месяц, главная причина — уволенный менеджер; его клиенты: 41 ушёл,
    ≈1,11 млн в месяц, крупнейший ушедший — «Сеть Уют-5» (≈260 тыс. в месяц); за ним в CRM — 61 клиент.

    Тест не называет менеджера: он находит его как главную группу падения (D-11 — литералов в src нет).
    """
    from kp_analyst.metrics.compare import compare

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    samara = {"region": "Самара"}
    r = compare(
        by="manager", filters=samara, a_from="2026-03", a_to="2026-05", b_from="2026-06", b_to="2026-10", db=out
    )
    assert r.per_month["a"] == pytest.approx(6_051_195, abs=1) and r.per_month["b"] == pytest.approx(4_322_008, abs=1)
    top = r.passport["top_decline"]["manager"]
    info = r.passport["managers"][top]
    assert info["fire_date"] == "2026-05-29" and info["crm_clients"] == 61

    coh = {"filters": {"manager": top}, "month_from": "2026-03", "month_to": "2026-05"}
    lost = compare(
        by="client",
        filters=samara,
        cohort=coh,
        a_from="2026-03",
        a_to="2026-05",
        b_from="2026-07",
        b_to="2026-10",
        db=out,
    )
    assert lost.lost["count"] == pytest.approx(41, abs=3)
    assert lost.lost["a_per_month"] == pytest.approx(1_113_415, rel=0.15)
    first = next(row for row in lost.rows if row["status"] == "ушёл")
    conn = sqlite3.connect(out)
    name = conn.execute(
        "SELECT client_name FROM clients WHERE client_id = ?", (int(first["client"].split("#")[1]),)
    ).fetchone()[0]
    conn.close()
    assert "Сеть Уют-5" in name and first["a_per_month"] == pytest.approx(260_000, rel=0.05)


def test_duplicates_found_on_real_export(tmp_path: Path) -> None:
    """I-01: дубли выгрузки — 705 строк, склад W02, 16–21.03.2026 на 2,55 млн (eval п.6); конфликтов ключа нет.

    Детектор не знает ни склада, ни дат — тест сверяет его находку с эталоном.
    """
    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    conn = sqlite3.connect(out)
    found = conn.execute(
        "SELECT class, MIN(value), MAX(value), GROUP_CONCAT(DISTINCT warehouse), SUM(rows), ROUND(SUM(amount)) "
        "FROM dq_findings WHERE class LIKE 'duplicate%' GROUP BY class"
    ).fetchall()
    conn.close()
    assert found == [("duplicate_exact", "2026-03-16", "2026-03-21", "W02", 705, 2551723.0)]


def test_units_and_discount_fractions_on_real_export(tmp_path: Path) -> None:
    """I-04: граммы — склад СК3 с 11.2025 (eval п.10), скидка долей — W03 с 01.07.2026 (eval п.9). Выручку не меняют.

    Детекторы не знают ни складов, ни дат, ни единиц — тест сверяет их находки с эталоном.
    """
    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    conn = sqlite3.connect(out)
    found = conn.execute(
        "SELECT class, GROUP_CONCAT(DISTINCT warehouse), MIN(substr(note, 1, 10)), SUM(rows) FROM dq_findings "
        "WHERE class IN ('unit_converted', 'discount_fraction') GROUP BY class ORDER BY class"
    ).fetchall()
    left = conn.execute("SELECT COUNT(*) FROM sales WHERE discount_norm > 0 AND discount_norm < 1").fetchone()
    drift = conn.execute("SELECT COUNT(*) FROM sales WHERE ABS(qty_norm * price_norm - qty * price) > 0.01").fetchone()
    conn.close()
    assert found == [("discount_fraction", "W03", "2026-07-01", 3664), ("unit_converted", "СК3", "2025-11-01", 728)]
    assert left == (0,) and drift == (0,)


def test_dangling_codes_on_real_export(tmp_path: Path) -> None:
    """I-05: код M24 есть в продажах и CRM (62 клиента, НН), но не в справочнике; пустой код — ~2,1 тыс. строк
    выручки 2026 года (eval п.13). Новых написаний городов на выгрузке нет. Детектор кодов не знает (D-11)."""
    from kp_analyst.etl.dq_report import report

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    items = {(i.cls, i.field, i.value): i for i in report(out)}
    assert {k for k in items if k[0] == "unknown_code"} == {
        ("unknown_code", "manager_code", "M24"),
        ("unknown_code", "clients.manager_code", "M24"),
    }
    assert items[("unknown_code", "clients.manager_code", "M24")].rows == 62
    assert items[("unknown_code", "manager_code", "M24")].hint.endswith("Нижний Новгород")
    assert not any(k[0] == "unknown_value" for k in items)
    conn = sqlite3.connect(out)
    (empty_2026,) = conn.execute(
        "SELECT SUM(rows) FROM dq_findings WHERE class = 'empty_code' AND period LIKE '2026-%'"
    ).fetchone()
    conn.close()
    assert 2000 <= empty_2026 <= 2200


def test_plan_fact_on_real_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """I-06: план в тыс. ₽ переведён в рубли, две версии сентября — действует последняя, не складываются
    (эталоны eval п. O-07, O-12). Код не знает ни регионов, ни версий — тест сверяет с эталоном."""
    from kp_analyst.metrics.plan_fact import plan_fact

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    aug = plan_fact(month_from="2026-08", month_to="2026-08")
    assert [(r["region"], r["pct"]) for r in aug.rows if not r["met"]] == [("Самара", 84.3), ("Набережные Челны", 91.1)]
    assert round(aug.plan / 1000, 1) == 30334.0 and aug.pct == 104.2
    sep = plan_fact(by=None, month_from="2026-09", month_to="2026-09")
    assert sep.pct == 114.0 and {v["version"]: v["pct_if_used"] for v in sep.versions} == {"v1": 104.9, "v2": 114.0}


def test_i09_metrics_on_real_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """I-09: категории и каналы сведены словарями, доля возвратов, клиенты по определениям (эталоны eval
    O-04, O-05, O-06, O-14). Код не знает ни категорий, ни каналов, ни клиентов (D-11)."""
    from kp_analyst.metrics.clients import count_clients
    from kp_analyst.metrics.query import query

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    monkeypatch.setenv("KP_CLEAN_DB", str(out))
    cats = query("revenue", by=["category"], month_from="2026-01", month_to="2026-10")
    assert [(r["category"], round(r["revenue"] / 1e6, 1)) for r in cats.rows[:3]] == [
        ("Чай, кофе", 84.9),
        ("Масло, соусы", 62.5),
        ("Крупа, мука", 44.8),
    ]
    q25 = query("revenue", by=["channel"], month_from="2025-07", month_to="2025-09")
    q26 = query("revenue", by=["channel"], month_from="2026-07", month_to="2026-09")
    named = {r["channel"] for r in q26.rows} - {"не определён"}
    assert named == {"HoReCa", "Опт", "Розница", "Сети"}
    assert round(next(r["revenue"] for r in q25.rows if r["channel"] == "Сети") / 1e6, 2) == 15.26
    assert q26.passport.returns["pct_of_revenue"] == 1.47
    c = count_clients()
    assert (c.crm["active"], c.crm["flag_spellings"], c.crm["unspecified"], c.crm["inn_with_several_cards"]) == (
        1460,
        7,
        46,
        48,
    )
    w3, w12 = c.windows
    assert (w3["buyers_in_crm"], w3["buyers_not_in_crm"], w3["buyers_unique_inn"], w12["buyers_in_crm"]) == (
        1284,
        15,
        1257,
        1479,
    )
    assert c.mismatch["active_in_crm_without_purchases"] == 182 and c.mismatch["inactive_in_crm_with_purchases"] == 5


def test_returns_spike_on_real_export(tmp_path: Path) -> None:
    """П-26 (D-55): на выгрузке детектор находит R07 в 2026-10 — в Уфе и по компании; детектор не знает ни
    кодов, ни регионов, ни месяцев (D-11). Число находок — для сверки с D-55, не цель."""
    from kp_analyst.etl.dq_report import spikes

    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    found = {(s.slice, s.code, s.month) for s in spikes(out) if s.in_answer}
    assert {("Уфа", "R07", "2026-10"), ("вся компания", "R07", "2026-10")} <= found


def test_dq_report_names_where_and_when(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """08 (D-65): отчёт качества называет склад и даты сбоев, склоняет и сворачивает кандидатов."""
    from kp_analyst.etl.dq_report import main, plural

    assert [plural(n, "строка", "строки", "строк") for n in (1, 3, 5, 11, 21, 112)] == [
        "1 строка",
        "3 строки",
        "5 строк",
        "11 строк",
        "21 строка",
        "112 строк",
    ]
    out = tmp_path / "clean.db"
    build([DEFAULT_SOURCE], out, load_dictionaries())
    assert main(["--db", str(out)]) == 0
    text = capsys.readouterr().out
    assert "склад W03: 2025-08-04 … 2025-08-09" in text and "склад W01: 2026-02-09 … 2026-02-14" in text
    assert "1 находка" in text and "… и ещё" in text and "1 находок" not in text
