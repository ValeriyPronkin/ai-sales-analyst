"""Лимит расходов на LLM: проверка до вызова (CONSTRAINTS, D-14).

Три лимита, общие на всех провайдеров: на вопрос, на сутки (по Москве), на ночь (окно из конфига).
Оценка до вызова — по пиковой цене и с запасом по токенам (D-24); факт после вызова — по usage.
"""

from __future__ import annotations

import datetime as dt
import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kp_analyst.config import Config, Limits, Price, Provider

MSK = dt.timezone(dt.timedelta(hours=3), "MSK")  # без перехода на летнее время с 2014 г.
CHARS_PER_TOKEN_ESTIMATE = 2.0  # с запасом: для русского текста реальное отношение выше


class BudgetExceeded(RuntimeError):
    def __init__(self, scope: str, spent: float, estimate: float, limit: float) -> None:
        self.scope, self.spent, self.estimate, self.limit = scope, spent, estimate, limit
        super().__init__(
            f"лимит «{scope}» {limit:.2f} ₽: уже {spent:.2f} ₽, вызов оценён в {estimate:.2f} ₽ — вызов не сделан"
        )


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN_ESTIMATE)


def cost_rub(provider: Provider, usd_rub: float, input_tokens: int, output_tokens: int, cached: int = 0) -> float:
    """Цена по пиковому тарифу. cached — сколько входных токенов попало в кэш."""
    p: Price = provider.price
    miss = max(input_tokens - cached, 0)
    amount = (cached * p.input_cache_hit + miss * p.input_cache_miss + output_tokens * p.output) / p.unit_tokens
    return amount * (usd_rub if p.currency == "USD" else 1.0)


class Ledger:
    """Учёт фактических расходов. Файл — в build/ (не в git)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._conn() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS spend (ts TEXT, question_id TEXT, provider TEXT, model TEXT, rub REAL)"
            )

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def record(self, ts: dt.datetime, question_id: str, provider: str, model: str, rub: float) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO spend VALUES (?, ?, ?, ?, ?)",
                (ts.astimezone(dt.UTC).isoformat(), question_id, provider, model, rub),
            )

    def spent_question(self, question_id: str) -> float:
        with self._conn() as c:
            row = c.execute("SELECT COALESCE(SUM(rub), 0) FROM spend WHERE question_id = ?", (question_id,))
            return float(row.fetchone()[0])

    def spent_since(self, since: dt.datetime) -> float:
        with self._conn() as c:
            row = c.execute(
                "SELECT COALESCE(SUM(rub), 0) FROM spend WHERE ts >= ?",
                (since.astimezone(dt.UTC).isoformat(),),
            )
            return float(row.fetchone()[0])


def night_start(now: dt.datetime, limits: Limits) -> dt.datetime | None:
    """Начало текущей ночи по Москве или None, если сейчас не ночь."""
    local = now.astimezone(MSK)
    start, end = limits.night_start_msk, limits.night_end_msk
    t = local.time()
    if start > end:  # окно через полночь, например 22:00–08:00
        if t >= start:
            day = local.date()
        elif t < end:
            day = local.date() - dt.timedelta(days=1)
        else:
            return None
    else:
        if not start <= t < end:
            return None
        day = local.date()
    return dt.datetime.combine(day, start, tzinfo=MSK)


@dataclass
class Budget:
    config: Config
    ledger: Ledger
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC)

    def __post_init__(self) -> None:
        self.started = self.now()  # начало прогона — для потолка per_run_rub

    def check(self, question_id: str, estimate: float) -> None:
        """Бросает BudgetExceeded до вызова провайдера, если любой из лимитов будет превышен."""
        lim = self.config.limits
        now = self.now()
        if lim.per_run_rub is not None:
            spent_run = self.ledger.spent_since(self.started)
            if spent_run + estimate > lim.per_run_rub:
                raise BudgetExceeded("на прогон", spent_run, estimate, lim.per_run_rub)
        spent_q = self.ledger.spent_question(question_id)
        if spent_q + estimate > lim.per_question_rub:
            raise BudgetExceeded("на вопрос", spent_q, estimate, lim.per_question_rub)
        day_start = dt.datetime.combine(now.astimezone(MSK).date(), dt.time(0, 0), tzinfo=MSK)
        spent_day = self.ledger.spent_since(day_start)
        if spent_day + estimate > lim.per_day_rub:
            raise BudgetExceeded("на сутки", spent_day, estimate, lim.per_day_rub)
        ns = night_start(now, lim)
        if ns is not None:
            spent_night = self.ledger.spent_since(ns)
            if spent_night + estimate > lim.per_night_rub:
                raise BudgetExceeded("на ночь", spent_night, estimate, lim.per_night_rub)
