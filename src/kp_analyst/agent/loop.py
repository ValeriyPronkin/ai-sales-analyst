"""Агентный цикл S4: один инструмент `query_revenue`, guard чисел, потолок времени и шагов (D-23, D-29).

Модель видит только агрегаты под псевдонимами (обёртка LLM, D-5, D-28). Человек получает ответ
с обратной подстановкой имён и паспорта всех чисел, на которые ответ опирается.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from kp_analyst.agent.numbers import collect_sources, mark_unverified, unverified_numbers
from kp_analyst.config import load_config
from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.llm import LLM, BudgetExceeded, ChatResponse, MockProvider, RawDataError, Usage
from kp_analyst.metrics.query import DIMENSIONS, QueryError, QueryResult, query

MAX_STEPS = 6
DEADLINE_S = 120.0  # D-23: жёсткий потолок на вопрос
TOOL_NAME = "query_revenue"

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
    }
]

SYSTEM_PROMPT = """Ты — аналитик продаж дистрибьютора. Отвечаешь руководителям филиалов по-русски, коротко и по делу.

Правила:
1. Любое число в ответе бери только из результата инструмента query_revenue. Сам не складывай, не дели и не \
считай проценты: доли групп уже есть в поле share_pct; если нужно другое число — вызови инструмент ещё раз.
2. outcome=no_entity — такого значения нет в данных: скажи об этом и назови, что есть. outcome=no_rows — за \
период данных нет: скажи об этом и укажи период, за который данные есть (data_coverage).
3. Если в caveats есть оговорки, которые меняют вывод, — упомяни их одной фразой.
4. Клиентов и менеджеров называй псевдонимами как есть (client#…, manager#…).
5. Сейчас умеешь считать только выручку. Если вопрос о другом (маржа, остатки, план) — скажи прямо, что \
этих данных пока нет, и предложи, что можешь посчитать по выручке. Ничего не выдумывай.
6. Месяцы — в формате ГГГГ-ММ. Если месяц в вопросе без года, возьми последний такой месяц в данных.

Регионы в данных: {regions}. Данные покрывают месяцы {coverage}."""

RETRY_PROMPT = (
    "В ответе есть числа, которых нет в результатах инструмента: {numbers}. Либо получи их вызовом "
    "query_revenue, либо убери из ответа. Не считай сам. Дай ответ заново."
)


@dataclass
class AskResult:
    question_id: str
    status: str  # ok | unverified | no_answer | budget | error
    answer: str
    passports: list[dict[str, Any]] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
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
    }


def human_passport(result: QueryResult) -> dict[str, Any]:
    return {"outcome": result.outcome, "total": result.total, "unit": result.unit, **asdict(result.passport)}


def run_tool(arguments: str | dict[str, Any] | None) -> QueryResult:
    args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"filters", "by", "month_from", "month_to", "limit"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    filters = dict(args.get("filters") or {})
    month = filters.get("month")
    if isinstance(month, list) and len(month) == 1:
        month = month[0]
    if isinstance(month, str) and not args.get("month_from") and not args.get("month_to"):
        # Месяц фильтром → период: тогда паспорт и оговорки считаются за этот месяц, а не за всю выгрузку.
        del filters["month"]
        args["month_from"] = args["month_to"] = month
    return query(
        "revenue",
        filters=filters or None,
        by=args.get("by") or None,
        month_from=args.get("month_from") or None,
        month_to=args.get("month_to") or None,
        limit=int(args.get("limit") or 20),
    )


def _system_prompt() -> str:
    regions = sorted(set(load_dictionaries().regions.values()))
    try:
        cov = query("revenue").passport.data_coverage
        coverage = f"с {cov['month_from']} по {cov['month_to']}"
    except QueryError:
        coverage = "неизвестно (нет clean.db)"
    return SYSTEM_PROMPT.format(regions=", ".join(regions), coverage=coverage)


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

    def ask(self, question: str, question_id: str | None = None) -> AskResult:
        qid = question_id or uuid.uuid4().hex[:12]
        started = self.clock()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": question},
        ]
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
                sources = collect_sources([*payloads, question])
                bad = unverified_numbers(last_text, sources)
                if bad and not retried:
                    retried = True
                    messages.append({"role": "assistant", "content": last_text})
                    numbers = ", ".join(n.raw for n in bad)
                    messages.append({"role": "user", "content": RETRY_PROMPT.format(numbers=numbers)})
                    continue
                status = "unverified" if bad else "ok"
                answer = mark_unverified(last_text, bad) if bad else last_text
                result = AskResult(qid, status, answer, passports, [n.raw for n in bad])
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

        result.answer = self.llm.guard.pseudonymizer.reveal(result.answer)
        result.steps = steps
        result.seconds = round(self.clock() - started, 2)
        result.cost_rub = round(self.llm.ledger.spent_question(qid), 4)
        result.model = model or self.llm.provider_cfg.model
        return result

    def _call_tool(
        self, call: dict[str, Any], payloads: list[dict[str, Any]], passports: list[dict[str, Any]]
    ) -> dict[str, Any]:
        fn = call.get("function") or {}
        if fn.get("name") != TOOL_NAME:
            return {"error": f"нет инструмента {fn.get('name')!r}; есть только {TOOL_NAME}"}
        try:
            result = run_tool(fn.get("arguments"))
        except (QueryError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        payload = tool_payload(result)
        payloads.append(payload)
        passports.append(human_passport(result))
        return payload


def demo_mock_reply(messages: list[dict[str, Any]]) -> ChatResponse:
    """Mock без сети для CI и демо без ключа: спрашивает итог выручки и пересказывает его."""
    last = messages[-1]
    if last.get("role") == "tool":
        data = json.loads(last["content"])
        if "total" not in data:
            return ChatResponse(f"Инструмент вернул ошибку: {data.get('error')}", model="mock")
        total = f"{data['total']:,.2f}".replace(",", " ").replace(".", ",")
        return ChatResponse(f"Выручка: {total} ₽ (mock: итог по всем данным).", usage=Usage(), model="mock")
    call = {"id": "mock-1", "type": "function", "function": {"name": TOOL_NAME, "arguments": "{}"}}
    return ChatResponse(None, tool_calls=[call], usage=Usage(), model="mock")


def build_agent(provider_name: str | None = None) -> Agent:
    """Агент из конфига. Провайдер: аргумент → KP_PROVIDER → default_provider. mock — ответ без сети."""
    provider_name = provider_name or os.environ.get("KP_PROVIDER") or None
    config = load_config()
    mock = MockProvider(demo_mock_reply) if config.provider(provider_name).kind == "mock" else None
    return Agent(LLM(config, provider_name=provider_name, provider=mock))
