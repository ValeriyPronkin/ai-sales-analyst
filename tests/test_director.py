"""Задание 11 (набор «директор»): классы провалов — по тесту на класс."""

from __future__ import annotations

from pathlib import Path

from kp_analyst.metrics.query import query

# Фикстура (conftest): клиент 1 — 1000 + 300, клиент 2 — 500 + 200 (выручка 2000 за весь период).


def test_concentration_counts_all_groups(clean_db: Path) -> None:
    r = query(by=["client"], limit=1)  # показана одна группа, концентрация — по всем
    c = r.concentration
    assert c is not None
    assert (c["groups"], c["top1_share_pct"], c["groups_for_50_pct"], c["groups_for_80_pct"]) == (2, 65.0, 1, 2)
    assert query(by=["month"]).concentration is None  # для месяцев не имеет смысла
