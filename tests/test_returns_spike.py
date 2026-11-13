"""П-26 (D-55): детектор всплеска возвратов по коду причины. Мутатор: всплеск разного размера в случайный код,
регион и месяц → найден; на чистых данных — доля ложных срабатываний. Пороги — не по выгрузке (D-11, D-33)."""

from __future__ import annotations

import random

import pytest

from kp_analyst.detectors.returns_spike import ALL, MIN_HISTORY, find_spikes

REGIONS = {"Большой": 10_000_000.0, "Средний": 3_000_000.0, "Малый": 300_000.0}  # выручка в месяц
CODES = {"A": 0.004, "B": 0.003, "C": 0.002, "D": 0.001}  # обычная доля возвратов кода к выручке
ANSWER_SHARE = 0.01  # порог ответа П-9 (config/dictionaries.toml [answer])
MONTHS = [f"{2024 + i // 12}-{i % 12 + 1:02d}" for i in range(24)]


def synthetic(seed: int) -> tuple[list[dict[str, object]], dict[tuple[str, str], float]]:
    """Возвраты с естественным разбросом: доля кода к выручке × логнормальный шум (σ = 0,5), иногда месяц без
    возвратов кода; выручка ±20 %."""
    rnd = random.Random(seed)
    revenue: dict[tuple[str, str], float] = {}
    returns: list[dict[str, object]] = []
    for region, base in REGIONS.items():
        for m in MONTHS:
            rev = base * rnd.uniform(0.8, 1.2)
            revenue[(region, m)] = rev
            revenue[(ALL, m)] = revenue.get((ALL, m), 0.0) + rev
            for code, rate in CODES.items():
                if rnd.random() < 0.1:
                    continue
                returns.append(
                    {"month": m, "code": code, "region": region, "amount": rev * rate * rnd.lognormvariate(0, 0.5)}
                )
    return returns, revenue


def spike(returns: list[dict[str, object]], rnd: random.Random, factor: float) -> tuple[str, str, str]:
    region, code = rnd.choice(list(REGIONS)), rnd.choice(list(CODES))
    month = rnd.choice(MONTHS[MIN_HISTORY:])
    base = next((r for r in returns if (r["region"], r["code"], r["month"]) == (region, code, month)), None)
    if base is None:
        base = {"month": month, "code": code, "region": region, "amount": 0.0}
        returns.append(base)
    base["amount"] = float(base["amount"]) + factor * CODES[code] * REGIONS[region]  # «+factor обычных месяцев»
    return region, code, month


def found(spikes: list, region: str, code: str, month: str) -> bool:
    return any((s.slice, s.code, s.month) == (region, code, month) for s in spikes)


@pytest.mark.parametrize("seed", range(20), ids=lambda s: f"seed={s}")
@pytest.mark.parametrize("factor", [30.0])  # ×10 — по доле найденных (≥ 95 %), см. test_detection_rate
def test_large_spike_found_in_own_slice(seed: int, factor: float) -> None:
    returns, revenue = synthetic(seed)
    region, code, month = spike(returns, random.Random(1000 + seed), factor)
    assert found(find_spikes(returns, revenue), region, code, month)


def test_small_region_spike_found_in_region_not_company() -> None:
    """Всплеск в малом регионе: внутри своего среза — заметен, в доле всей компании — тонет."""
    hits_region = hits_company = 0
    for seed in range(20):
        returns, revenue = synthetic(seed)
        rnd = random.Random(2000 + seed)
        month = rnd.choice(MONTHS[MIN_HISTORY:])
        code = rnd.choice(list(CODES))
        returns.append({"month": month, "code": code, "region": "Малый", "amount": 10 * CODES[code] * 300_000})
        sp = find_spikes(returns, revenue)
        hits_region += found(sp, "Малый", code, month)
        hits_company += found(sp, ALL, code, month)
    assert hits_region >= 16 and hits_company < hits_region  # мощность при ×10 в малом срезе — см. D-55


def test_detection_rate_and_false_positives_reported() -> None:
    """Сводка для D-55: доля найденных по размеру всплеска и ложные срабатывания на чистых данных."""
    series_months = len(REGIONS) * len(CODES) * (len(MONTHS) - MIN_HISTORY)
    fp = fp_answer = 0
    for seed in range(50):
        returns, revenue = synthetic(seed)
        clean = [s for s in find_spikes(returns, revenue) if s.slice != ALL]
        fp += len(clean)
        fp_answer += sum(1 for s in clean if s.share >= ANSWER_SHARE)  # дошли бы до ответа (П-9)
    fp_rate = fp / (50 * series_months)
    rates = {}
    for factor in (3.0, 5.0, 10.0):
        hit = 0
        for seed in range(50):
            returns, revenue = synthetic(seed)
            where = spike(returns, random.Random(3000 + seed), factor)
            hit += found(find_spikes(returns, revenue), *where)
        rates[factor] = hit / 50
    print(f"\nложные: {fp_rate:.2%} точек ряда, до ответа — {fp_answer}; найдено по размеру: {rates}")
    # измеренные характеристики (D-55) с запасом: ложные ≤ 2 % точек, до ответа ≤ 0,5 %; ×10 — почти всегда
    assert fp_rate < 0.02 and fp_answer / (50 * series_months) < 0.005
    assert rates[10.0] >= 0.95 and rates[3.0] <= rates[5.0] <= rates[10.0]


def test_new_code_after_silent_history() -> None:
    returns, revenue = synthetic(1)
    returns.append({"month": MONTHS[-1], "code": "НОВЫЙ", "region": "Средний", "amount": 50_000.0})
    sp = [s for s in find_spikes(returns, revenue) if s.code == "НОВЫЙ"]
    assert {s.slice for s in sp} == {"Средний", ALL} and all(s.z is None for s in sp)


def test_no_spikes_before_min_history() -> None:
    returns, revenue = synthetic(2)
    returns.append({"month": MONTHS[MIN_HISTORY - 1], "code": "A", "region": "Большой", "amount": 10_000_000.0})
    assert not found(find_spikes(returns, revenue), "Большой", "A", MONTHS[MIN_HISTORY - 1])


def test_two_levels_close_the_gap() -> None:
    """D-62 (решение человека): ответ — логарифмы; dq_report — ещё и линейная «кандидат, проверить». Вместе
    уровни находят ×5 всегда, а ложные линейной в ответ не идут (их класс — returns_spike_candidate)."""
    rates = {}
    for factor in (3.0, 5.0):
        hit_answer = hit_any = 0
        for seed in range(50):
            returns, revenue = synthetic(seed)
            where = spike(returns, random.Random(3000 + seed), factor)
            log_hit = found(find_spikes(returns, revenue), *where)
            hit_answer += log_hit
            hit_any += log_hit or found(find_spikes(returns, revenue, "linear"), *where)
        rates[factor] = (hit_answer / 50, hit_any / 50)
    print(f"\nответ / ответ+кандидаты: {rates}")
    assert rates[5.0][1] == 1.0 and rates[3.0][1] >= 0.85
    assert all(a <= b for a, b in rates.values())
