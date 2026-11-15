"""Задание 13 (скрытая половина eval): классы провалов — по тесту на класс."""

from __future__ import annotations

from pathlib import Path

from kp_analyst.agent.question import inherits_context


def test_anaphora_on_this_keeps_context() -> None:
    # цепочка «ушедшие клиенты → сколько денег мы на этом теряем?» — уточнение, а не новый вопрос
    for q in ("Сколько денег мы на этом теряем?", "А сколько мы на них потеряли?", "Что делать с ними дальше?"):
        assert inherits_context(q), q
    assert not inherits_context("Какая выручка Самары в этом месяце по категориям?")  # «в этом месяце» — период


def test_open_period_detector() -> None:
    from kp_analyst.detectors.open_period import find_open_tail

    days = [f"2026-09-{d:02d}" for d in range(1, 31)] + [f"2026-10-{d:02d}" for d in range(1, 32)]
    daily = []
    for d in days:
        late = d >= "2026-10-25"
        daily += [(d, "A", 70 if late else 3), (d, "B", 30 if late else 97)]
    tail = find_open_tail(daily, {"B": 120})
    assert tail and (tail.status, tail.date_from, tail.date_to) == ("A", "2026-10-25", "2026-10-31")
    assert tail.share_usual == 0.03 and tail.share_tail == 0.7
    # у статуса бывают возвраты — это уже отгрузки, не «открытый» статус
    assert find_open_tail(daily, {"A": 5, "B": 120}) is None
    # обычный конец без хвоста — находки нет
    flat = [(d, s, n) for d in days for s, n in (("A", 3), ("B", 97))]
    assert find_open_tail(flat, {"B": 1}) is None


def test_discount_format_change_named_first(clean_db: Path) -> None:
    from kp_analyst.metrics.discounts import discount_stats

    r = discount_stats(by="region")
    assert r.outcome == "ok" and r.total["lines"] > 0
    assert {"avg_pct", "weighted_avg_pct", "raw_avg_pct", "lines_with_discount_pct"} <= set(r.total)


def test_year_in_words() -> None:
    from kp_analyst.agent.question import month_without_year, normalize_year_words

    assert normalize_year_words("Выручка Казани в марте двадцать пятого") == "Выручка Казани в марте 2025"
    assert normalize_year_words("в двадцать шестом году") == "в 2026 году"
    assert normalize_year_words("за двадцать четвёртый") == "за 2024"
    assert normalize_year_words("в марте прошлого") == "в марте прошлого года"
    assert normalize_year_words("в этом месяце") == "в этом месяце"
    # после нормализации года нет допущения «год не указан»
    assert month_without_year(normalize_year_words("Выручка в марте двадцать пятого"), "2025-01", "2026-10") is None


def test_per_month_label_on_period_total() -> None:
    from kp_analyst.agent.loop import per_month_mislabel

    payloads = [{"a": 3_340_000.0, "per_month": {"a": 1_110_000.0}, "lost": {"a_per_month": 1_110_000.0}}]
    assert per_month_mislabel("Они давали 3,34 млн ₽ в месяц.", payloads) == "3,34 млн"  # сумма за период
    assert per_month_mislabel("Они давали 1,11 млн ₽ в месяц.", payloads) is None
    assert per_month_mislabel("За период — 3,34 млн ₽.", payloads) is None


def test_mine_without_city_says_assumption(tmp_path: Path, clean_db: Path) -> None:
    from kp_analyst.agent.loop import MINE_HINT, MINE_NO_CITY
    from test_agent import make_agent, scripted, text, tool_call

    agent, _ = make_agent(
        tmp_path, clean_db, scripted(tool_call({"by": ["client"]}), text("Клиенты: client#1 — 1 300 ₽."))
    )
    r = agent.ask("Сколько дают мои клиенты?")
    assert r.answer.startswith(MINE_NO_CITY)
    agent2, mock2 = make_agent(
        tmp_path, clean_db, scripted(tool_call({"filters": {"region": "Альфа"}}), text("Альфа — 1 300 ₽."))
    )
    r2 = agent2.ask("Сколько дают мои клиенты?", city="Альфа")
    assert MINE_NO_CITY not in r2.answer
    assert any(m.get("content") == MINE_HINT.format(city="Альфа") for m in mock2.calls[0])


def test_no_year_line_before_refusal(tmp_path: Path, clean_db: Path) -> None:
    from test_agent import make_agent, scripted, text

    # вопрос вне задачи про месяц без года после конца данных: без расчёта — без строки о годе
    agent, _ = make_agent(tmp_path, clean_db, scripted(text("Это вне моей роли: погоду не прогнозирую.")))
    r = agent.ask("Какая погода будет в декабре?")
    assert "Год не указан" not in r.answer and "считаю" not in r.answer.split("\n")[0]


def test_top_return_reason_has_clients_and_shipments(clean_db: Path) -> None:
    from kp_analyst.metrics.returns import returns_breakdown

    r = returns_breakdown(by="reason")
    top = r.rows[0]
    d = top["detail"]
    assert d["top_clients"] and d["top_clients"][0]["client"].startswith("client#")
    assert d["shipments_from"] and d["first_seen"]


def test_group_reference_does_not_pass_focus(tmp_path: Path, clean_db: Path) -> None:
    from test_agent import make_agent, scripted, text, tool_call

    ctx = {
        "metric": "revenue",
        "filters": {"region": ["Альфа"]},
        "month_from": "2025-01",
        "month_to": "2025-02",
        "by": ["client"],
        "compare": {"a_from": "2025-01", "a_to": "2025-01", "b_from": "2025-02", "b_to": "2025-02"},
        "focus": {"client": "client#1", "share_pct": 80.0},
    }
    agent, mock = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Итого 2 000 ₽.")))
    agent.ask("Сколько денег мы на этом теряем?", context=ctx)
    sent = next(str(m["content"]) for m in mock.calls[0] if str(m.get("content")).startswith("Контекст прошлого"))
    assert "focus" not in sent
    agent2, mock2 = make_agent(tmp_path, clean_db, scripted(tool_call({}), text("Итого 2 000 ₽.")))
    agent2.ask("А сколько её клиентов ушло?", context=ctx)
    sent2 = next(str(m["content"]) for m in mock2.calls[0] if str(m.get("content")).startswith("Контекст прошлого"))
    assert "focus" in sent2  # «её» — про один объект: focus нужен
