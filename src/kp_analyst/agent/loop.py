"""Агентный цикл S4: один инструмент `query_revenue`, guard чисел, потолок времени и шагов (D-23, D-29).

Модель видит только агрегаты под псевдонимами (обёртка LLM, D-5, D-28). Человек получает ответ
с обратной подстановкой имён и паспорта всех чисел, на которые ответ опирается.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from kp_analyst.agent.numbers import Number, collect_sources, extract_numbers, mark_unverified, unverified_numbers
from kp_analyst.agent.question import (
    CLARIFY_TEXT,
    MONTH_NAMES,
    MonthAssumption,
    looks_like_followup,
    missing_years,
    month_from_context,
)
from kp_analyst.config import Provider, load_config
from kp_analyst.detectors.gaps import PREFIX as GAP_PREFIX
from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.llm import LLM, BudgetExceeded, ChatResponse, MockProvider, RawDataError, Usage
from kp_analyst.metrics.compare import CompareResult, compare
from kp_analyst.metrics.query import DIMENSIONS, QueryError, QueryResult, query

MAX_STEPS = 6
DEADLINE_S = 120.0  # D-23: жёсткий потолок на вопрос
TOOL_NAME = "query_revenue"
COMPARE_TOOL = "compare_revenue"

_DIM_LIST = list(DIMENSIONS)
_FILTER_VALUE = {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": (
                "Выручка (руб.) из очищенной выгрузки продаж: итог, разбивка по измерениям и доли групп "
                "(share_pct, % от итога), паспорт расчёта и оговорки по качеству данных. "
                "Клиенты и менеджеры — псевдонимы client#ID и manager#КОД."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filters": {
                        "type": "object",
                        "description": "Фильтры: измерение → значение или список значений.",
                        "properties": {d: _FILTER_VALUE for d in _DIM_LIST},
                        "additionalProperties": False,
                    },
                    "by": {
                        "type": "array",
                        "items": {"type": "string", "enum": _DIM_LIST},
                        "description": "Группировка. Пусто — только итог.",
                    },
                    "month_from": {"type": "string", "description": "Первый месяц, ГГГГ-ММ, включительно."},
                    "month_to": {"type": "string", "description": "Последний месяц, ГГГГ-ММ, включительно."},
                    "limit": {"type": "integer", "description": "Сколько групп показать (до 50), хвост — «прочие»."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": COMPARE_TOOL,
            "description": (
                "Сравнение выручки двух периодов (A — раньше, B — позже) в одном срезе: изменение итога, разбивка "
                "изменения по группам (change, change_pct; share_pct — доля группы во всём падении или во всём росте), "
                "сумма падения (decline) и роста (growth), ушедшие "
                "(были в A, нет в B) и новые группы, оговорки обоих периодов. Для вопросов «почему выросло/упало», "
                "«кто ушёл», «за счёт кого»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "by": {
                        "type": "string",
                        "enum": [d for d in _DIM_LIST if d != "month"],
                        "description": "По чему разложить изменение.",
                    },
                    "a_from": {"type": "string", "description": "Период A: первый месяц, ГГГГ-ММ."},
                    "a_to": {"type": "string", "description": "Период A: последний месяц, ГГГГ-ММ."},
                    "b_from": {"type": "string", "description": "Период B: первый месяц, ГГГГ-ММ."},
                    "b_to": {"type": "string", "description": "Период B: последний месяц, ГГГГ-ММ."},
                    "filters": {
                        "type": "object",
                        "description": "Срез: измерение → значение или список значений.",
                        "properties": {d: _FILTER_VALUE for d in _DIM_LIST if d != "month"},
                        "additionalProperties": False,
                    },
                    "limit": {"type": "integer", "description": "Сколько групп показать (до 50), хвост — «прочие»."},
                },
                "required": ["by", "a_from", "a_to", "b_from", "b_to"],
                "additionalProperties": False,
            },
        },
    },
]
TOOL_NAMES = {TOOL_NAME, COMPARE_TOOL}

SYSTEM_PROMPT = """Ты — аналитик продаж дистрибьютора. Отвечаешь руководителям филиалов по-русски, коротко и по делу.

Правила:
1. Любое число в ответе бери только из результатов инструментов. Сам не складывай, не дели и не считай \
проценты: доли групп — share_pct; выручка в день и её изменение — per_day, per_day_change_pct; изменения между \
периодами и доли групп в падении/росте — compare_revenue (share_pct упавшей группы подписывай «доля в общем \
падении», выросшей — «доля в общем росте»). Если нужно другое число — вызови инструмент ещё раз.
2. outcome=no_entity — такого значения нет в данных: скажи об этом и назови, что есть. outcome=no_rows — за \
период данных нет: скажи об этом и укажи период, за который данные есть (data_coverage).
3. Если в caveats есть оговорки, которые меняют вывод, — перескажи их одной фразой с суммой, как есть. \
Не пиши, что оговорка «не влияет» на итог: по данным это не проверить.
4. Клиентов и менеджеров называй псевдонимами как есть (client#…, manager#…).
5. Сейчас умеешь считать только выручку. Если вопрос о другом (маржа, остатки, план) — скажи прямо, что \
этих данных пока нет, и предложи, что можешь посчитать по выручке. Ничего не выдумывай.
6. Месяцы — в формате ГГГГ-ММ. Если месяц в вопросе без года, возьми последний такой месяц в данных и назови допущение.
7. Возвраты (поле returns) не вычтены из выручки: назови их сумму за тот же период и срез одной строкой.
8. Первая строка ответа — «Понял как: <город или срез>, <период>, <показатель>». Если по вопросу нельзя понять, \
что считать, — переспроси, не гадай.
9. Если дан контекст прошлого вопроса, а новый вопрос — уточнение («а по Казани?», «а в марте?»), меняй только \
то, что названо в уточнении; остальное (город, период, показатель) бери из контекста.
10. «Почему упало/выросло», «кто ушёл», «за счёт кого» — сначала compare_revenue по клиентам или менеджерам, \
затем, если нужно, ещё раз по другому измерению. Сначала проверь оговорки: если изменение объясняется сбоем \
данных (пропуск, масштаб), скажи об этом первым.

Регионы в данных: {regions}. Данные покрывают месяцы {coverage}."""

RETRY_NUMBERS = (
    "В ответе есть числа, которых нет в результатах инструмента: {numbers}. Либо получи их вызовом "
    "query_revenue, либо убери из ответа. Не считай сам."
)
RETRY_YEAR = (
    "Год в вопросе не указан. Первой строкой напиши «Год не указан — считаю {chosen}», а вариант за {others} дай "
    "одной строкой в конце (вызови инструмент и за {others})."
)
RETRY_CLAIM = (
    "Ты пишешь «{claim}» — по данным это не проверить. Перескажи оговорку как есть: сколько и на какую сумму, "
    "без вывода о влиянии."
)
RETRY_SCALE = (
    "В оговорках расчёта есть поправка масштаба цены: «{note}». Скажи об этом в ответе одной фразой — "
    "человек должен знать, что число исправлено (или может быть завышено)."
)
RETRY_GAP = (
    "В оговорках расчёта есть пропуск в данных: «{note}». Скажи об этом в ответе одной фразой и назови даты "
    "пропуска — человек должен знать, что итог занижен."
)
# Оговорки, которые нельзя опустить: число исправлено детектором, может быть завышено (I-02, D-34)
# или занижено пропуском в данных (I-03, D-35)
MUST_MENTION = ("Исправлен масштаб", "Подозрение на масштаб", GAP_PREFIX)
GAP_WORDS = re.compile(r"пропуск|не\s+выгру[зж]|нет\s+данных|нет\s+продаж|данных\s+нет", re.IGNORECASE)
GAP_DATES = re.compile(r"(\d{2})\.(\d{2})–(\d{2})\.(\d{2})\.\d{4}")


RETRY_ESTIMATE = (
    "Число {num} — оценка инструмента, а не факт. Назови его оценкой (например, «≈ … по оценке») и скажи, "
    "как посчитано: {formula}."
)
ESTIMATE_WORDS = re.compile(r"оцен|≈|~|примерно|около|ориентировочно|порядка", re.IGNORECASE)
ESTIMATE_FIELDS = ("estimate_missing", "estimate_month_full")


def estimate_unlabelled(text: str, payloads: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Число-оценка из инструмента названо в ответе как факт (без «оценка», «≈», «примерно»)."""
    if ESTIMATE_WORDS.search(text):
        return None
    for p in payloads:
        for est in p.get("estimates", []):
            values = [float(est[k]) for k in ESTIMATE_FIELDS if k in est]
            for num in extract_numbers(text):
                if any(abs(abs(v) - e) <= tol + 1e-9 * e for v, tol in num.candidates for e in values):
                    return num.raw, str(est.get("formula", ""))
    return None


def gap_mentioned(text: str, note: str) -> bool:
    """В ответе сказано о пропуске и названы его первый и последний день (в любом виде: «04.08», «4 августа»)."""
    m = GAP_DATES.search(note)
    if not GAP_WORDS.search(text) or not m:
        return False
    days = re.findall(r"(?<!\d)0?(\d{1,2})(?!\d)", text)
    return str(int(m.group(1))) in days and str(int(m.group(3))) in days


# «на итог не влияет», «не сказывается», «не затрагивает» — недоказуемо по нашим данным
UNPROVEN_CLAIM = re.compile(r"не\s+(?:влия|сказыва|затрагива|отража)\w*", re.IGNORECASE)


@dataclass
class AskResult:
    question_id: str
    status: str  # ok | unverified | no_answer | budget | error
    answer: str
    passports: list[dict[str, Any]] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)  # что не исправилось после повтора (кроме чисел)
    understood: dict[str, Any] | None = None  # как понят вопрос — контекст для уточнения (D-32)
    steps: int = 0
    seconds: float = 0.0
    cost_rub: float = 0.0
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def tool_payload(result: QueryResult) -> dict[str, Any]:
    """Что уходит в LLM: агрегаты, доли и смысловая часть паспорта. SQL и хэши — только человеку."""
    rows = []
    for row in result.rows:
        r = dict(row)
        if result.by and result.total:
            r["share_pct"] = round(r["revenue"] / result.total * 100, 1)
        rows.append(r)
    p = result.passport
    return {
        "outcome": result.outcome,
        "metric": result.metric,
        "unit": result.unit,
        "total": result.total,
        "lines": result.lines,
        "by": result.by,
        "rows": rows,
        "formula": p.formula,
        "filters": p.filters,
        "period": p.period,
        "data_coverage": p.data_coverage,
        "caveats": p.caveats,
        "returns": {k: p.returns[k] for k in ("amount", "count", "basis", "note") if k in p.returns},
        "estimates": p.estimates,
    }


def human_passport(result: QueryResult) -> dict[str, Any]:
    return {
        "outcome": result.outcome,
        "total": result.total,
        "unit": result.unit,
        "by": result.by,
        **asdict(result.passport),
    }


# --- контекст разговора (D-32): только метрика, фильтры, период, группировка ------------------------

CONTEXT_KEYS = {"metric", "filters", "month_from", "month_to", "by", "compare"}
COMPARE_KEYS = ("a_from", "a_to", "b_from", "b_to")
_MAX_CONTEXT_VALUES = 10
_MAX_CONTEXT_VALUE_LEN = 80


class ContextError(ValueError):
    """Контекст прошлого ответа не прошёл проверку."""


def _month_ok(v: Any) -> bool:
    return v is None or (isinstance(v, str) and len(v) == 7 and v[4] == "-" and (v[:4] + v[5:]).isdigit())


def clean_context(ctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """Контекст приходит от клиента — проверяем по белому списку, лишнего в модель не передаём."""
    if not ctx:
        return None
    extra = set(ctx) - CONTEXT_KEYS
    if extra:
        raise ContextError(f"лишние поля контекста: {', '.join(sorted(extra))}")
    if ctx.get("metric", "revenue") != "revenue":
        raise ContextError("в контексте неизвестная метрика")
    filters: dict[str, list[str]] = {}
    for dim, values in (ctx.get("filters") or {}).items():
        vals = values if isinstance(values, list) else [values]
        if dim not in DIMENSIONS or len(vals) > _MAX_CONTEXT_VALUES:
            raise ContextError(f"фильтр контекста не принят: {dim}")
        if not all(isinstance(v, str) and 0 < len(v) <= _MAX_CONTEXT_VALUE_LEN for v in vals):
            raise ContextError(f"значения фильтра {dim} не приняты")
        filters[dim] = list(vals)
    by = ctx.get("by") or []
    if not isinstance(by, list) or any(b not in DIMENSIONS for b in by):
        raise ContextError("группировка контекста не принята")
    if not (_month_ok(ctx.get("month_from")) and _month_ok(ctx.get("month_to"))):
        raise ContextError("период контекста — ГГГГ-ММ")
    out: dict[str, Any] = {
        "metric": "revenue",
        "filters": filters,
        "month_from": ctx.get("month_from"),
        "month_to": ctx.get("month_to"),
        "by": by,
    }
    cmp = ctx.get("compare")
    if cmp is not None:
        if not isinstance(cmp, dict) or set(cmp) != set(COMPARE_KEYS) or not all(_month_ok(cmp[k]) for k in cmp):
            raise ContextError("сравнение в контексте: a_from, a_to, b_from, b_to — ГГГГ-ММ")
        out["compare"] = {k: cmp[k] for k in COMPARE_KEYS}
    return out


def understood_from(passport: dict[str, Any]) -> dict[str, Any]:
    p = passport.get("period") or {}
    periods = passport.get("periods")
    if periods:  # паспорт сравнения (compare_revenue)
        return {
            "metric": "revenue",
            "filters": passport.get("filters") or {},
            "month_from": p.get("month_from"),
            "month_to": p.get("month_to"),
            "by": passport.get("by") or [],
            "compare": {
                "a_from": periods["a"]["month_from"],
                "a_to": periods["a"]["month_to"],
                "b_from": periods["b"]["month_from"],
                "b_to": periods["b"]["month_to"],
            },
        }
    return {
        "metric": passport.get("metric", "revenue"),
        "filters": passport.get("filters") or {},
        "month_from": p.get("month_from"),
        "month_to": p.get("month_to"),
        "by": passport.get("by") or [],
    }


def _month_text(ym: str) -> str:
    return f"{MONTH_NAMES[int(ym[5:7])]} {ym[:4]}"


_BY_TEXT = {
    "month": "месяцам",
    "region": "регионам",
    "warehouse": "складам",
    "client": "клиентам",
    "manager": "менеджерам",
}
_FILTER_TEXT = {"warehouse": "склад", "client": "клиент", "manager": "менеджер", "month": "месяц"}


def _range_text(mf: str, mt: str) -> str:
    if mf == mt:
        return _month_text(mf)
    if mf[:4] == mt[:4]:
        return f"{MONTH_NAMES[int(mf[5:7])]} — {_month_text(mt)}"
    return f"{_month_text(mf)} — {_month_text(mt)}"


def understood_text(u: dict[str, Any]) -> str:
    """«Понял как: Казань, февраль 2026, выручка» — из того, что реально посчитано."""
    f = u.get("filters") or {}
    parts = [", ".join(f["region"]) if f.get("region") else "все регионы"]
    parts += [f"{_FILTER_TEXT.get(d, d)} {', '.join(v)}" for d, v in f.items() if d not in ("region", "month")]
    mf, mt = u.get("month_from"), u.get("month_to")
    cmp = u.get("compare")
    if cmp:
        a, b = _range_text(cmp["a_from"], cmp["a_to"]), _range_text(cmp["b_from"], cmp["b_to"])
        by = f" по {', '.join(_BY_TEXT.get(x, x) for x in u['by'])}" if u.get("by") else ""
        return "Понял как: " + ", ".join([*parts, f"изменение выручки: {a} → {b}{by}"])
    if f.get("month"):
        parts.append(" и ".join(_month_text(m) for m in f["month"]))
    elif mf and mt:
        if mf == mt:
            parts.append(_month_text(mf))
        elif mf[:4] == mt[:4]:
            parts.append(f"{MONTH_NAMES[int(mf[5:7])]} — {_month_text(mt)}")
        else:
            parts.append(f"{_month_text(mf)} — {_month_text(mt)}")
    elif mf or mt:
        parts.append(f"с {_month_text(mf)}" if mf else f"по {_month_text(mt or '')}")
    else:
        parts.append("весь период данных")
    metric = "выручка" + (f" по {', '.join(_BY_TEXT.get(b, b) for b in u['by'])}" if u.get("by") else "")
    parts.append(metric)
    return "Понял как: " + ", ".join(parts)


def context_message(ctx: dict[str, Any]) -> str:
    return (
        "Контекст прошлого вопроса в этом разговоре (как он был понят и посчитан): "
        + json.dumps(ctx, ensure_ascii=False)
        + ". Если новый вопрос — уточнение, меняй только то, что в нём названо."
    )


def _primary(passports: list[dict[str, Any]], assumption: MonthAssumption | None) -> dict[str, Any] | None:
    if assumption:
        for p in passports:
            if (p.get("period") or {}).get("month_from") == assumption.chosen:
                return p
    compared = [p for p in passports if p.get("periods") and p.get("outcome") == "ok"]
    if compared:
        return compared[-1]  # сравнение — главный расчёт ответа; итоги периодов — его части
    return next((p for p in passports if p.get("outcome") == "ok"), passports[0] if passports else None)


def with_understood_line(answer: str, line: str | None) -> str:
    """Первая строка ответа — «Понял как: …». Если посчитано по данным, строку пишет код (её нельзя «перепутать»)."""
    lines = answer.splitlines()
    if line:
        lines = [x for x in lines if not x.strip().lower().startswith("понял как")]
        return line + "\n\n" + "\n".join(lines).strip()
    if lines and lines[0].strip().lower().startswith("понял как"):
        return answer
    return "Понял как: без расчёта по данным.\n\n" + answer


def _next_month(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y + 1:04d}-01" if m == 12 else f"{y:04d}-{m + 1:02d}"


def months_to_period(filters: dict[str, Any], args: dict[str, Any]) -> None:
    """Месяцы фильтром → период (D-36): паспорт, оговорки и «Понял как» считаются за эти месяцы, а не за всю выгрузку.

    Подряд идущие месяцы («июль и август») — целиком в период, фильтр убирается. Месяцы с разрывом остаются фильтром,
    а период сужается до первого и последнего из них.
    """
    raw = filters.get("month")
    if raw is None:
        return
    months = sorted({str(m) for m in (raw if isinstance(raw, list) else [raw])})
    if not months or not all(_month_ok(m) for m in months):
        return
    lo = max(months[0], args.get("month_from") or months[0])
    hi = min(months[-1], args.get("month_to") or months[-1])
    args["month_from"], args["month_to"] = lo, hi
    run = [months[0]]
    while run[-1] < months[-1]:
        run.append(_next_month(run[-1]))
    if run == months:
        del filters["month"]
    else:
        filters["month"] = months


def run_compare(arguments: str | dict[str, Any] | None) -> CompareResult:
    args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"by", "a_from", "a_to", "b_from", "b_to", "filters", "limit"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    return compare(
        by=str(args.get("by") or ""),
        a_from=str(args.get("a_from") or ""),
        a_to=str(args.get("a_to") or ""),
        b_from=str(args.get("b_from") or ""),
        b_to=str(args.get("b_to") or ""),
        filters=args.get("filters") or None,
        limit=int(args.get("limit") or 10),
    )


def compare_payload(r: CompareResult) -> dict[str, Any]:
    """Что уходит в LLM из сравнения: итоги периодов, изменение, разбивка, оговорки обоих периодов."""
    caveats = list(dict.fromkeys([*r.a.passport.caveats, *r.b.passport.caveats]))
    return {
        "tool": COMPARE_TOOL,
        "outcome": r.outcome,
        "by": r.by,
        "period_a": r.a.passport.period,
        "period_b": r.b.passport.period,
        "total_a": r.a.total,
        "total_b": r.b.total,
        "change": r.change,
        "change_pct": r.change_pct,
        "decline": r.decline,
        "growth": r.growth,
        "rows": r.rows,
        "lost": r.lost,
        "new": r.new,
        "formula": r.passport["formula"],
        "filters": r.passport["filters"],
        "data_coverage": r.passport["data_coverage"],
        "caveats": caveats,
        "estimates": [*r.a.passport.estimates, *r.b.passport.estimates],
        "returns_a": {k: r.a.passport.returns.get(k) for k in ("amount", "count")},
        "returns_b": {k: r.b.passport.returns.get(k) for k in ("amount", "count")},
    }


def run_tool(arguments: str | dict[str, Any] | None) -> QueryResult:
    args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"filters", "by", "month_from", "month_to", "limit"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    filters = dict(args.get("filters") or {})
    months_to_period(filters, args)
    return query(
        "revenue",
        filters=filters or None,
        by=args.get("by") or None,
        month_from=args.get("month_from") or None,
        month_to=args.get("month_to") or None,
        limit=int(args.get("limit") or 20),
    )


def data_coverage() -> tuple[str | None, str | None]:
    try:
        cov = query("revenue").passport.data_coverage
    except QueryError:
        return None, None
    return cov["month_from"], cov["month_to"]


def _system_prompt(cov_from: str | None, cov_to: str | None) -> str:
    regions = sorted(set(load_dictionaries().regions.values()))
    coverage = f"с {cov_from} по {cov_to}" if cov_from else "неизвестно (нет clean.db)"
    return SYSTEM_PROMPT.format(regions=", ".join(regions), coverage=coverage)


def answer_issues(
    text: str, payloads: list[dict[str, Any]], question: str, assumption: MonthAssumption | None
) -> tuple[list[Number], list[str], list[str]]:
    """Что не так с ответом: числа без источника; подсказки для повтора; короткие названия проблем."""
    bad = unverified_numbers(text, collect_sources([*payloads, question]))
    prompts: list[str] = []
    issues: list[str] = []
    if bad:
        prompts.append(RETRY_NUMBERS.format(numbers=", ".join(n.raw for n in bad)))
    if assumption and missing_years(text, assumption):
        others = ", ".join(assumption.others) or "другие годы"
        prompts.append(RETRY_YEAR.format(chosen=assumption.chosen, others=others))
        issues.append(f"не назван год или второй вариант: {', '.join(missing_years(text, assumption))}")
    caveats = [c for p in payloads for c in p.get("caveats", [])]
    scale = next((c for c in caveats if c.startswith(MUST_MENTION[:2])), None)
    if scale and "масштаб" not in text.lower():
        prompts.append(RETRY_SCALE.format(note=scale))
        issues.append("не сказано о поправке масштаба цены")
    gap = next((c for c in caveats if c.startswith(GAP_PREFIX) and not gap_mentioned(text, c)), None)
    if gap:
        prompts.append(RETRY_GAP.format(note=gap))
        issues.append("не сказано о пропуске в данных с датами")
    unlabelled = estimate_unlabelled(text, payloads)
    if unlabelled:
        prompts.append(RETRY_ESTIMATE.format(num=unlabelled[0], formula=unlabelled[1]))
        issues.append("оценка названа как факт")
    claim = UNPROVEN_CLAIM.search(text)
    if claim:
        prompts.append(RETRY_CLAIM.format(claim=claim.group(0)))
        issues.append(f"недоказуемое утверждение: «{claim.group(0)}»")
    return bad, prompts, issues


class Agent:
    def __init__(
        self,
        llm: LLM,
        max_steps: int = MAX_STEPS,
        deadline_s: float = DEADLINE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.llm = llm
        self.max_steps = max_steps
        self.deadline_s = deadline_s
        self.clock = clock

    def ask(self, question: str, question_id: str | None = None, context: dict[str, Any] | None = None) -> AskResult:
        qid = question_id or uuid.uuid4().hex[:12]
        started = self.clock()
        ctx = clean_context(context)
        if ctx is None and looks_like_followup(question):
            # «А по Казани?» без прошлого вопроса — переспрашиваем, а не гадаем; модель не нужна
            return AskResult(qid, "clarify", CLARIFY_TEXT, model=served_model(self.llm.provider_cfg))
        cov_from, cov_to = data_coverage()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _system_prompt(cov_from, cov_to)},
            {"role": "user", "content": question},
        ]
        if ctx:
            messages.append({"role": "system", "content": context_message(ctx)})
        assumption = month_from_context(question, (ctx or {}).get("month_from"), cov_from, cov_to)
        if assumption:
            messages.append({"role": "system", "content": assumption.hint()})
        payloads: list[dict[str, Any]] = []
        passports: list[dict[str, Any]] = []
        retried = False
        steps = 0
        model = ""
        result: AskResult | None = None
        last_text = ""

        try:
            while steps < self.max_steps:
                if self.clock() - started > self.deadline_s:
                    break
                steps += 1
                resp: ChatResponse = self.llm.chat(qid, messages, TOOLS, step=f"step{steps}")
                model = resp.model or model
                if resp.tool_calls:
                    messages.append({"role": "assistant", "content": resp.content, "tool_calls": resp.tool_calls})
                    for call in resp.tool_calls:
                        content = self._call_tool(call, payloads, passports)
                        messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": content})
                    continue
                last_text = (resp.content or "").strip()
                bad, prompts, issues = answer_issues(last_text, payloads, question, assumption)
                if prompts and not retried:
                    retried = True
                    messages.append({"role": "assistant", "content": last_text})
                    messages.append({"role": "user", "content": " ".join(prompts) + " Дай ответ заново."})
                    continue
                status = "unverified" if bad or issues else "ok"
                answer = mark_unverified(last_text, bad) if bad else last_text
                result = AskResult(qid, status, answer, passports, [n.raw for n in bad], issues)
                break
        except BudgetExceeded as exc:
            result = AskResult(qid, "budget", f"Ответ не получен: {exc}.", passports)
        except RawDataError as exc:
            result = AskResult(qid, "error", f"Ответ не получен: защита данных остановила вызов ({exc}).", passports)
        except (httpx.HTTPError, RuntimeError, NotImplementedError) as exc:
            # Нет ключа, сеть, таймаут, 5xx провайдера — ответ со статусом, а не 500. Текст ключа сюда не попадает:
            # ключ только в заголовке запроса, а в сообщениях httpx — URL и код ответа.
            result = AskResult(qid, "error", f"Модель недоступна: {type(exc).__name__}: {str(exc)[:200]}", passports)

        if result is None:
            note = "Не досчитано: упёрлись в лимит шагов или времени (D-23)."
            if passports:
                note += " Подтверждённые числа — в паспортах ниже."
            if last_text:
                sources = collect_sources([*payloads, question])
                note = mark_unverified(last_text, unverified_numbers(last_text, sources)) + "\n\n" + note
            result = AskResult(qid, "no_answer", note, passports)

        primary = _primary(passports, assumption)
        if result.status in ("ok", "unverified"):
            result.understood = understood_from(primary) if primary else None
            line = understood_text(result.understood) if result.understood else None
            result.answer = with_understood_line(result.answer, line)
        result.answer = self.llm.guard.pseudonymizer.reveal(result.answer)
        result.steps = steps
        result.seconds = round(self.clock() - started, 2)
        result.cost_rub = round(self.llm.ledger.spent_question(qid), 4)
        result.model = model or served_model(self.llm.provider_cfg)
        return result

    def _call_tool(
        self, call: dict[str, Any], payloads: list[dict[str, Any]], passports: list[dict[str, Any]]
    ) -> dict[str, Any]:
        fn = call.get("function") or {}
        name = fn.get("name")
        if name not in TOOL_NAMES:
            return {"error": f"нет инструмента {name!r}; есть {', '.join(sorted(TOOL_NAMES))}"}
        try:
            if name == COMPARE_TOOL:
                cmp = run_compare(fn.get("arguments"))
                payload = compare_payload(cmp)
                passports.extend([human_passport(cmp.a), human_passport(cmp.b), cmp.passport])
            else:
                result = run_tool(fn.get("arguments"))
                payload = tool_payload(result)
                passports.append(human_passport(result))
        except (QueryError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        payloads.append(payload)
        return payload


def demo_mock_reply(messages: list[dict[str, Any]]) -> ChatResponse:
    """Mock без сети для CI и демо без ключа: спрашивает итог выручки и пересказывает его."""
    last = messages[-1]
    if last.get("role") == "tool":
        data = json.loads(last["content"])
        if "total" not in data:
            return ChatResponse(f"Инструмент вернул ошибку: {data.get('error')}", model="mock")
        total = f"{data['total']:,.2f}".replace(",", " ").replace(".", ",")
        text = f"Выручка: {total} ₽ (mock: итог по всем данным)."
        # Обязательные оговорки пересказывает и mock — как это должна делать модель (D-34)
        must = [c for c in data.get("caveats", []) if c.startswith(MUST_MENTION)]
        if must:
            text += "\n\nОговорки: " + " ".join(must)
        return ChatResponse(text, usage=Usage(), model="mock")
    call = {"id": "mock-1", "type": "function", "function": {"name": TOOL_NAME, "arguments": "{}"}}
    return ChatResponse(None, tool_calls=[call], usage=Usage(), model="mock")


def served_model(provider: Provider) -> str:
    """Имя модели, которую провайдер реально отдаёт (deepseek-chat → deepseek-flash, D-24) — одно на всех экранах."""
    return str((provider.extra or {}).get("served_as") or provider.model)


def build_agent(provider_name: str | None = None) -> Agent:
    """Агент из конфига. Провайдер: аргумент → KP_PROVIDER → default_provider. mock — ответ без сети."""
    provider_name = provider_name or os.environ.get("KP_PROVIDER") or None
    config = load_config()
    mock = MockProvider(demo_mock_reply) if config.provider(provider_name).kind == "mock" else None
    return Agent(LLM(config, provider_name=provider_name, provider=mock))
