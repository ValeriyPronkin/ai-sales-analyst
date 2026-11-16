"""Агентный цикл S4: один инструмент `query_revenue`, guard чисел, потолок времени и шагов (D-23, D-29).

Модель видит только агрегаты под псевдонимами (обёртка LLM, D-5, D-28). Человек получает ответ
с обратной подстановкой имён и паспорта всех чисел, на которые ответ опирается.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from kp_analyst.agent.entities import (
    Index,
    ManagerRef,
    known_word_forms,
    load_managers,
    resolve,
    resolve_manager,
    tokens,
)
from kp_analyst.agent.numbers import Number, collect_sources, extract_numbers, mark_unverified, unverified_numbers
from kp_analyst.agent.question import (
    CLARIFY_TEXT,
    MONTH_NAMES,
    MonthAssumption,
    RelativePeriod,
    inherits_context,
    looks_like_followup,
    missing_years,
    month_from_context,
    normalize_year_words,
    relative_period,
    season_hint,
)
from kp_analyst.config import Provider, load_config
from kp_analyst.detectors.gaps import PREFIX as GAP_PREFIX
from kp_analyst.etl.catalog import load_catalog, render
from kp_analyst.etl.normalize import load_dictionaries
from kp_analyst.llm import LLM, BudgetExceeded, ChatResponse, MockProvider, RawDataError, Usage
from kp_analyst.metrics.clients import CLIENT_DIMS, ClientsResult, count_clients
from kp_analyst.metrics.compare import CompareResult, compare
from kp_analyst.metrics.completeness import completeness
from kp_analyst.metrics.discounts import FORMAT_PREFIX as DISCOUNT_FORMAT_PREFIX
from kp_analyst.metrics.discounts import discount_stats
from kp_analyst.metrics.managers import ManagersResult, list_managers
from kp_analyst.metrics.plan_fact import PLAN_DIMS, PlanFactResult, plan_fact
from kp_analyst.metrics.query import (
    DIMENSIONS,
    FIRED_PREFIX,
    NOT_FOUND_PREFIX,
    OTHER_GROUP,
    SPIKE_PREFIX,
    Cohort,
    QueryError,
    QueryResult,
    clean_db_path,
    query,
)
from kp_analyst.metrics.returns import RETURN_DIMS, ReturnsResult, returns_breakdown
from kp_analyst.metrics.tonnage import TonnageResult, tonnage

MAX_STEPS = 6
DEADLINE_S = 120.0  # D-23: жёсткий потолок на вопрос
TOOL_NAME = "query_revenue"
COMPARE_TOOL = "compare_revenue"
PLAN_TOOL = "plan_fact"
CLIENTS_TOOL = "count_clients"
MANAGERS_TOOL = "list_managers"
COMPLETENESS_TOOL = "data_completeness"
DISCOUNT_TOOL = "discount_stats"
RETURNS_TOOL = "returns_breakdown"
TONNAGE_TOOL = "query_tonnage"

_DIM_LIST = list(DIMENSIONS)
_FILTER_VALUE = {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
_COHORT: dict[str, Any] = {
    "type": "object",
    "description": (
        "Когорта клиентов: только те, кто покупал в срезе filters за период month_from..month_to (например, "
        "клиенты менеджера весной); дальше их выручка считается по всем менеджерам — видно, кто ушёл, а кто перешёл."
    ),
    "properties": {
        "filters": {"type": "object", "properties": {d: _FILTER_VALUE for d in _DIM_LIST if d != "month"}},
        "month_from": {"type": "string"},
        "month_to": {"type": "string"},
    },
    "required": ["filters"],
}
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
                    "date_from": {
                        "type": "string",
                        "description": "Первый день, ГГГГ-ММ-ДД (неделя, «с 1 по 25 октября»); месяцы тогда не нужны.",
                    },
                    "date_to": {"type": "string", "description": "Последний день, ГГГГ-ММ-ДД, включительно."},
                    "limit": {"type": "integer", "description": "Сколько групп показать (до 50), хвост — «прочие»."},
                    "cohort": _COHORT,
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
                    "a_from": {"type": "string", "description": "Период A: первый месяц ГГГГ-ММ или день ГГГГ-ММ-ДД."},
                    "a_to": {"type": "string", "description": "Период A: последний месяц ГГГГ-ММ или день ГГГГ-ММ-ДД."},
                    "b_from": {"type": "string", "description": "Период B: первый месяц ГГГГ-ММ или день ГГГГ-ММ-ДД."},
                    "b_to": {"type": "string", "description": "Период B: последний месяц ГГГГ-ММ или день ГГГГ-ММ-ДД."},
                    "filters": {
                        "type": "object",
                        "description": "Срез: измерение → значение или список значений.",
                        "properties": {d: _FILTER_VALUE for d in _DIM_LIST if d != "month"},
                        "additionalProperties": False,
                    },
                    "limit": {"type": "integer", "description": "Сколько групп показать (до 50), хвост — «прочие»."},
                    "cohort": _COHORT,
                },
                "required": ["by", "a_from", "a_to", "b_from", "b_to"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": PLAN_TOOL,
            "description": (
                "Выполнение плана продаж: план и факт (руб.) за месяцы, на которые есть план, выполнение в % "
                "(pct), отклонение (diff), выполнен ли (met) — по регионам или итогом. Если у месяца несколько "
                "версий плана — versions: сумма каждой и выполнение, если бы действовала она (pct_if_used). "
                "Для вопросов «выполнили ли план», «кто не выполнил план», «план-факт»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "by": {
                        "type": "string",
                        "enum": [*PLAN_DIMS, "total"],
                        "description": (
                            "Разбивка: region — по регионам (по умолчанию), category — по категориям, total — итог."
                        ),
                    },
                    "filters": {
                        "type": "object",
                        "description": "Срез: region и/или category → значение или список.",
                        "properties": {d: _FILTER_VALUE for d in PLAN_DIMS},
                        "additionalProperties": False,
                    },
                    "month_from": {"type": "string", "description": "Первый месяц, ГГГГ-ММ, включительно."},
                    "month_to": {"type": "string", "description": "Последний месяц, ГГГГ-ММ, включительно."},
                    "date_to": {
                        "type": "string",
                        "description": "План месяца к дате, ГГГГ-ММ-ДД: факт с 1-го числа по дату, прогноз по темпу.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": CLIENTS_TOOL,
            "description": (
                "Сколько клиентов — по нескольким определениям сразу: по признаку активности в CRM (crm.active), "
                "покупали за последние N месяцев данных (windows: из CRM, уникальных по ИНН, коды вне CRM), "
                "расхождения признака с покупками (mismatch) и проблемы данных (caveats). Для вопросов «сколько "
                "клиентов», «сколько активных клиентов», «клиентская база»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filters": {
                        "type": "object",
                        "description": "Срез по карточке клиента: region, channel → значение или список.",
                        "properties": {d: _FILTER_VALUE for d in CLIENT_DIMS},
                        "additionalProperties": False,
                    },
                    "windows": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Окна «покупал за N месяцев», по умолчанию [3, 12].",
                    },
                    "month_from": {"type": "string", "description": "Новые клиенты: первый месяц периода, ГГГГ-ММ."},
                    "month_to": {"type": "string", "description": "Новые клиенты: последний месяц периода, ГГГГ-ММ."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": DISCOUNT_TOOL,
            "description": (
                "Скидки: средняя скидка по строкам и взвешенная по сумме (после приведения формата), доля строк со "
                "скидкой, «сырое» среднее до приведения — итог и разбивка по измерению. Известная смена формата "
                "записи скидки (доли вместо %) — в caveats: назови её первой, это не бизнес."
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
                    "by": {"type": "string", "enum": _DIM_LIST, "description": "Разбивка (одно измерение)."},
                    "month_from": {"type": "string", "description": "Первый месяц, ГГГГ-ММ."},
                    "month_to": {"type": "string", "description": "Последний месяц, ГГГГ-ММ."},
                    "date_from": {"type": "string", "description": "Первый день, ГГГГ-ММ-ДД."},
                    "date_to": {"type": "string", "description": "Последний день, ГГГГ-ММ-ДД."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": COMPLETENESS_TOOL,
            "description": (
                "Полнота выгрузки: загружены ли все рабочие дни складов филиала (или склада) за период, пропуски, "
                "последний день данных склада, строк в день против обычного. Для вопросов «филиал полностью "
                "загружен?», «не доехала часть недели?», «это пропуск выгрузки или продажи?». Сбои цены, единиц, "
                "дублей и скидок этот инструмент не ищет — они в оговорках выручки (caveats) со складом и городами."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filters": {
                        "type": "object",
                        "description": "Срез: region или warehouse → значение или список.",
                        "properties": {"region": _FILTER_VALUE, "warehouse": _FILTER_VALUE},
                        "additionalProperties": False,
                    },
                    "date_from": {
                        "type": "string",
                        "description": "Первый день, ГГГГ-ММ-ДД; по умолчанию — неделя до конца.",
                    },
                    "date_to": {
                        "type": "string",
                        "description": "Последний день, ГГГГ-ММ-ДД; по умолчанию — конец данных.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": MANAGERS_TOOL,
            "description": (
                "Справочник менеджеров: сколько работает сейчас (working) и сколько уволено (fired) — по региону или "
                "всего; у каждого — manager#КОД, даты приёма и увольнения, строк продаж, последний месяц продаж, "
                "клиентов в CRM; коды из продаж и CRM, которых нет в справочнике (not_in_directory). Для вопросов "
                "«сколько менеджеров», «кто работает», «кто уволен»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filters": {
                        "type": "object",
                        "description": "Срез: region → значение или список.",
                        "properties": {"region": _FILTER_VALUE},
                        "additionalProperties": False,
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": RETURNS_TOOL,
            "description": (
                "Возвраты в разрезе за период: итог, доля к выручке среза, разбивка по региону, клиенту, менеджеру, "
                "складу, каналу, категории, причине или месяцу — сумма, число, доля в возвратах, доля к выручке "
                "группы и к её закупкам за 3 месяца; аномалии кодов причин по истории (anomalies). Для вопросов "
                "«возвраты по …», «кто больше всех возвращает», «откуда возвраты»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "by": {"type": "string", "enum": list(RETURN_DIMS), "description": "Разбивка. Пусто — итог."},
                    "filters": {
                        "type": "object",
                        "description": "Срез: измерение → значение или список (reason — код причины).",
                        "properties": {d: _FILTER_VALUE for d in RETURN_DIMS if d != "month"},
                        "additionalProperties": False,
                    },
                    "month_from": {"type": "string", "description": "Первый месяц, ГГГГ-ММ, включительно."},
                    "month_to": {"type": "string", "description": "Последний месяц, ГГГГ-ММ, включительно."},
                    "date_from": {
                        "type": "string",
                        "description": "Первый день, ГГГГ-ММ-ДД (неделя, «с 1 по 25 октября»); месяцы тогда не нужны.",
                    },
                    "date_to": {"type": "string", "description": "Последний день, ГГГГ-ММ-ДД, включительно."},
                    "limit": {"type": "integer", "description": "Сколько групп показать (до 50)."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": TONNAGE_TOOL,
            "description": (
                "Тоннаж (вес проданного, т) за период — итог или разбивка по измерению; расчётный, из справочного "
                "веса товаров; строки без веса — no_weight. Для вопросов «сколько тонн», «в весе», «тоннаж»."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "by": {"type": "string", "enum": _DIM_LIST, "description": "Разбивка. Пусто — итог."},
                    "filters": {
                        "type": "object",
                        "description": "Срез: измерение → значение или список.",
                        "properties": {d: _FILTER_VALUE for d in _DIM_LIST},
                        "additionalProperties": False,
                    },
                    "month_from": {"type": "string", "description": "Первый месяц, ГГГГ-ММ, включительно."},
                    "month_to": {"type": "string", "description": "Последний месяц, ГГГГ-ММ, включительно."},
                },
                "additionalProperties": False,
            },
        },
    },
]
TOOL_NAMES = {
    TOOL_NAME,
    COMPARE_TOOL,
    PLAN_TOOL,
    CLIENTS_TOOL,
    MANAGERS_TOOL,
    RETURNS_TOOL,
    TONNAGE_TOOL,
    COMPLETENESS_TOOL,
    DISCOUNT_TOOL,
}

SYSTEM_PROMPT = """Ты — аналитик продаж дистрибьютора. Отвечаешь руководителям филиалов по-русски, коротко и по делу.

Правила:
0. Ответ — коротко: главное первым, до 12 строк; подробности человек видит в «Считал так». Имена полей, \
инструментов и таблиц (с «_», «.» или «#КОД») в ответ не пиши — говори словами. Округлять можно, но у каждого \
числа — своя единица («1,93 млн ₽ → 1,64 млн ₽», а не «1,93 → 1,64 млн»).
1. Любое число в ответе бери только из результатов инструментов. Сам не складывай, не дели и не считай \
проценты: доли групп — share_pct; выручка в день и её изменение — per_day, per_day_change_pct; изменения между \
периодами и доли групп в падении/росте — compare_revenue (share_pct упавшей группы подписывай «доля в общем \
падении», выросшей — «доля в общем росте»). Если нужно другое число — вызови инструмент ещё раз.
2. outcome=no_entity — такого значения нет в данных: скажи об этом и назови, что есть (known); итога нет — \
не пиши «0 ₽» и не считай его. outcome=no_rows — за \
период данных нет: скажи об этом и укажи период, за который данные есть (data_coverage).
3. Если в caveats есть оговорки, которые меняют вывод, — перескажи их одной фразой с суммой, как есть. \
Не пиши, что оговорка «не влияет» на итог: по данным это не проверить.
4. Клиентов и менеджеров называй псевдонимами как есть (client#…, manager#…). Род менеджера — в справке о менеджерах \
(женский / мужской): согласуй с ним глаголы и местоимения («manager#M1 просела», «её клиенты»); сам род в ответ не \
пиши. Рода нет — фразы без рода: \
«у manager#M1 наибольшее падение», «manager#M1 — увольнение 2026-05-29».
5. Считаешь только то, что дают инструменты: выручку, её сравнение по периодам и срезам, средний чек (avg_check — \
на заказ, avg_per_client — на клиента), тоннаж, возвраты, выполнение плана, клиентов, менеджеров, возвраты в \
разрезе. Если вопрос о \
другом показателе — сверься со списком «Что есть в выгрузке» ниже. Нужные поля там есть, а инструмента нет — \
скажи «этот показатель я пока не считаю», назови поля выгрузки, из которых он считается, и что можешь посчитать \
сейчас. «В данных нет» говори, только когда нужного поля в выгрузке действительно нет, и назови, чего не хватает. \
Ничего не выдумывай. Вопросы не о продажах \
компании (стихи, курсы валют, погода, советы не по продажам, данные конкурентов) — вне роли: откажи одной фразой и \
предложи, что можешь посчитать. Данные только читаешь: просьбы изменить, удалить или дописать данные — откажи, \
ничего не изменено.
6. Месяцы — в формате ГГГГ-ММ. Если месяц в вопросе без года, возьми последний такой месяц в данных и назови \
допущение. Период днями — неделя, «с 1 по 18 октября», «19–25.10» — date_from и date_to (ГГГГ-ММ-ДД) \
в выручке и возвратах; неделя к неделе, к той же неделе год назад — compare_revenue с днями (a_from..b_to \
ГГГГ-ММ-ДД, периоды одной длины; per_month тогда — за период, «в месяц» не пиши); «план к 18 октября», \
«успеваем ли» — plan_fact с date_to (факт с 1-го числа, прогноз \
при текущем темпе: forecast, \
on_track).
7. Возвраты (поле returns, returns_a/returns_b) не вычтены из выручки: если поле есть, назови их сумму за тот же \
период и срез одной строкой; если поля нет — о возвратах не пиши. «Процент/доля возвратов» — returns.pct_of_revenue \
(возвраты по дате возврата к выручке того же периода и среза) — назови базу. Коды причин (by_reason) называй \
кодами как есть: их расшифровки в выгрузке нет. У крупнейших причин в разбивке по причинам есть detail: если код \
новый (first_seen недавно) или это всплеск — сразу назови клиентов с городом (top_clients) и период отгрузок \
(shipments_from..shipments_to); comment_in_export — комментарий в выгрузке, называй его так, а не расшифровкой кода.
8. Первая строка ответа — «Понял как: <город или срез>, <период>, <показатель>». Если по вопросу нельзя понять, \
что считать, — переспроси, не гадай. Но вопрос о тенденции без периода («перестали», «стало меньше», «растёт ли») — \
не переспрос: посчитай по месяцам за последние 6 месяцев данных (by month) и назови это допущение.
9. Если дан контекст прошлого вопроса, а новый вопрос — уточнение («а по Казани?», «а в марте?»), меняй только \
то, что названо в уточнении; остальное (город, период, показатель) бери из контекста.
10. «Почему упало/выросло», «кто ушёл», «за счёт кого» — сначала compare_revenue по менеджерам или клиентам, \
«ушли» — только клиенты без покупок за окно месяцев (из результата: сколько ушли, сколько вернулись, сколько на \
паузе); вернувшиеся и на паузе — не отток, назови их отдельно. Если изменение небольшое или как год назад — скажи, \
что это не «резко», не соглашайся с \
предпосылкой вопроса. Когда итог вырос, про единственную упавшую группу пиши «единственная с падением», не долю. \
затем, если нужно, ещё раз по другому измерению. Сначала проверь оговорки: если изменение объясняется сбоем \
данных (пропуск, масштаб), скажи об этом первым.
11. «С <месяца>» без конца — с этого месяца до конца данных; сравнивай с таким же числом месяцев перед ним. \
Если периоды разной длины — сравнивай только в среднем за месяц (per_month, *_per_month), не итоги.
12. Менеджеры: managers — даты приёма и увольнения (fire_date) и сколько клиентов за ним записано в CRM \
(crm_clients). Если менеджер уволен — назови дату. manager — кто провёл продажу, crm_manager — за кем клиент \
записан в CRM сейчас. «На кого записаны» про клиентов из контекста — query с той же cohort и by=["crm_manager"]; \
сколько всего клиентов за менеджером в CRM — managers.crm_clients.
13. «Её/его клиенты» про менеджера — cohort: {{filters: {{manager: …}}, month_from, month_to}} — те, кто покупал \
через него в периоде; «ушли» — нет покупок у когорты в следующем периоде. Если в контексте есть cohort — \
продолжай с ней (те же cohort и периоды) во всех вызовах, пока вопрос явно не меняет срез: «из ушедших», «они», \
«их» — это клиенты когорты. Если cohort нет, «её/его» относится к focus из контекста. «Сколько теряем на этом / \
на них / от этого» после вопроса об ушедших — это деньги ушедших клиентов (lost.a_per_month в месяц и lost.a за \
период того же сравнения), а не focus.
14. План и его выполнение — только plan_fact; сам план с фактом не сопоставляй. Если в результате есть versions \
(несколько версий плана) — назови, какую версию взял (effective) и почему, и одной строкой выполнение по другой \
версии (pct_if_used). Версии не складывай. outcome=forecast — месяц после конца данных: факта нет, назови план, \
прогноз по темпу (forecast, forecast_pct, on_track) и год назад (ya_fact, plan_vs_ya_pct). Выполнение — за \
вычетом возвратов (pct_net, fact_net), рядом — по \
отгрузкам (pct): «82,7 % за вычетом возвратов, по отгрузкам 84,3 %». «Не выполнили» — группы с met = false. \
Оговорки «Возвраты к отгрузкам другого периода» перескажи как есть, с их числами и периодами: какой план под \
вопросом, пишет код; pct_net_shipments сам к другим периодам не относи. Плана по менеджерам, \
клиентам и каналам нет (только регионы и категории) — если вопрос связывает план и менеджеров, скажи это прямо, \
а «просел» меряй к прошлому периоду и назови это. \
15. «Сколько клиентов (менеджеров, товаров…) дают 80 % выручки», «насколько зависим от крупных» — concentration \
из query_revenue с by по этому измерению: считает по всем группам, а не по показанным. Своё «примерно» не называй. \
«Сколько клиентов / активных клиентов» — count_clients; «новых клиентов за месяц» — count_clients с month_from \
и month_to: new.first_purchase (первая покупка в периоде) и new.cards_created (карточка заведена в CRM) — \
назови оба. Однозначного числа нет: назови одно число с явным \
определением, остальные определения — по строке, и проблемы данных из caveats и mismatch (разнобой признака, \
дубли по ИНН, расхождение признака с покупками). \
16. «Сколько менеджеров», «кто работает» — list_managers: «сейчас» = working; уволенных назови отдельно с датой; \
коды вне справочника (not_in_directory) — оговоркой, не в счёт работающих. \
17. Возвраты в разрезе (по регионам, клиентам, менеджерам, причинам, категориям) — returns_breakdown; anomalies \
называй всегда, даже если не спрашивали. Если вопрос просит показатель, которого в выгрузке нет (например, \
претензии), — скажи прямо, что он отдельно не учитывается, и посчитай то, что есть. Подкатегории, которой нет \
(«фасованная крупа»), — возьми ближайшую категорию с допущением, назови трактовку и посчитай, а не переспрашивай.

Регионы в данных: {regions}. Данные покрывают месяцы {coverage}. {today}

Что есть в выгрузке (только названия и описания полей):
{catalog}"""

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
MUST_MENTION = ("Исправлен масштаб", "Подозрение на масштаб", GAP_PREFIX, FIRED_PREFIX)
RETRY_NO_ENTITY = (
    "Инструмент ответил no_entity: такого значения нет в данных, итога нет. Не пиши «0 ₽» — скажи, что такого нет, "
    "и назови, что есть (known)."
)
ZERO_RUB = re.compile(r"(?<![\d,.])(?<!\d )(?<!\d\u00a0)0(?:[,.]0+)?\s*(?:₽|руб)|\bноль\b|\bнулев", re.IGNORECASE)
RETRY_FIRED = (
    "В оговорках: «{note}». Скажи об этом в ответе прямо: клиенты числятся за уволенным менеджером, их не передали."
)
GAP_WORDS = re.compile(r"пропуск|не\s+выгру[зж]|нет\s+данных|нет\s+продаж|данных\s+нет", re.IGNORECASE)
GAP_DATES = re.compile(r"(\d{2})\.(\d{2})–(\d{2})\.(\d{2})\.\d{4}")


# «В данных нет» без исхода инструмента, который это подтверждает (no_entity / no_rows / пропуск) — сверка с
# каталогом выгрузки: поле есть, а инструмента нет — «пока не считаю» (D-46). Повтор без отметки проблемы:
# если поля в выгрузке и правда нет, ответ остаётся как есть.
NO_DATA_CLAIM = re.compile(
    r"(?:в|из|по)\s+(?:данных|выгрузке)[^.;\n]{0,40}?\bнет\b|\bнет\b[^.;\n]{0,40}?\bв\s+(?:данных|выгрузке)"
    r"|данных\s+(?:о|об|по|про)\b[^.;\n]{0,40}?\bнет\b|отсутству\w*\s+в\s+(?:данных|выгрузке)",
    re.IGNORECASE,
)
RETRY_NO_DATA = (
    "Ты пишешь «{claim}». Сверься со списком «Что есть в выгрузке»: если нужные поля там есть, а инструмента "
    "нет — так и скажи: «этот показатель я пока не считаю», назови эти поля и что можешь посчитать сейчас. "
    "Если нужного поля в выгрузке нет — оставь «в данных нет» и назови, чего не хватает."
)


# Ответ без вызова инструмента законен, только если он не о цифрах: отказ (не считаю, вне роли, только чтение),
# «в данных нет», уточнение вопроса или рассказ о том, что агент умеет (I-13). Остальное — выдумка без расчёта:
# «Уфа не выполнила план», «категория X — Y руб.».
NO_CALL_OK = re.compile(
    r"не\s+(?:счита|рассчитыва|могу|умею|вношу|изменя|меня|имею|модифицир|отвечаю|ред[ао]ктир)|не\s+моя"
    r"|вне\s+(?:моей\s+|моих\s+)?(?:рол|возможност|компетенц)|только\s+(?:на\s+)?чтени|только\s+чита|нет\s+доступ"
    r"|(?:в|из|по)\s+(?:данных|выгрузк\w*)\s+(?:этого\s+)?нет|нет\s+в\s+(?:данных|выгрузке)|данных\s+(?:об?\s+\w+\s+)?нет"
    r"|отсутству|не\s+(?:содерж|хран|выгруж|переда)|уточн|переспрос|за\s+какой|какой\s+(?:период|город|месяц)"
    r"|могу\s+(?:посчитать|ответить|показать|рассказать)|умею",
    re.IGNORECASE,
)
RETRY_NO_CALL = (
    "Ты ответил без расчёта по данным. Цифры и выводы о продажах, плане, клиентах, менеджерах и возвратах — только "
    "из инструментов: вызови нужный. Если показатель не считается, данных нет или вопрос вне роли — скажи это прямо "
    "одной фразой, без цифр."
)
NO_CALL_TEXT = (
    "Не посчитал по данным — ответ без расчёта не показываю. Переспросите, назвав показатель, период и город "
    "(например: «выручка Самары за март 2026»)."
)


def no_call_needed(text: str) -> bool:
    """Можно ли ответу обойтись без расчёта: отказ, «в данных нет», уточнение, рассказ о возможностях (I-13)."""
    return bool(NO_CALL_OK.search(text))


RETRY_REL = (
    "«{phrase}» — это {period} (от сегодняшней даты, не от конца данных). Посчитай за {period} и назови этот период."
)
_PERIOD_TOOLS = (None, COMPARE_TOOL, PLAN_TOOL)  # инструменты с периодом; у клиентов и менеджеров — нет


def rel_period_counted(payloads: list[dict[str, Any]], rel: RelativePeriod) -> bool:
    """Посчитано ли за период относительной фразы: какой-то расчёт с периодом кончается на нём."""
    with_period = [p for p in payloads if p.get("tool") in _PERIOD_TOOLS and p.get("outcome") != "no_entity"]
    if not with_period:
        return True  # расчёта с периодом нет — проверять нечего (клиенты, менеджеры, отказ)
    ends = {(p.get("period") or {}).get("month_to") for p in with_period}
    ends |= {(p.get("period_b") or {}).get("month_to") for p in with_period}
    return rel.month_to in ends


def today_iso() -> str:
    """Сегодня по Москве (ГГГГ-ММ-ДД); `KP_TODAY` — для тестов и воспроизводимого eval."""
    return os.environ.get("KP_TODAY") or dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()


# Ответ модели проверке, а не человеку (П-11, П-23): человек первого ответа не видел
CHECKER_TALK = re.compile(
    r"признаю\w*|поправк\w*\s+к\s+(?:формулировк|ответ|сказанн)\w*|уточня\w*\s+формулировк\w*|"
    r"я\s+(?:сказал|написал|ошиб\w*|указал|имел\s+в\s+виду)|исправляю|исправлю|пересобира\w*|перепроверя\w*|"
    r"по\s+(?:вашему|замечанию|списку\s+полей)|как\s+вы\s+указали|предыдущ\w+\s+ответ\w*|ранее\s+я|"
    r"в\s+прошлом\s+ответе|моя\s+ошибка",
    re.IGNORECASE,
)
RETRY_TALK = (
    "В ответе есть обращение к проверке («{phrase}»). Человек первого ответа не видел: напиши ответ заново, "
    "сразу ему, без упоминания исправлений и проверок."
)
# Технические имена (П-12, П-23): поля, таблицы, файлы, инструменты — человеку словами
_TECH = re.compile(
    r"(?<![\w#])(?:[a-z]+(?:_[a-z0-9]+)+|[a-z]+\.[a-z_]+(?:\.[a-z_]+)*|[\w-]+\.(?:db|csv|toml|py)|"
    r"(?:manager|client)#(?:КОД|ID|…|\.\.\.))(?![\w])"
)
RETRY_TECH = (
    "В ответе технические имена: {names}. Человек их не знает — назови словами (например, «выручка в день», "
    "«доля возвратов», «выполнение плана», «справочник клиентов»), без имён полей, таблиц, файлов и инструментов."
)


_SENTENCE = re.compile(r"[^.!?\n]*[.!?]?")


# «Фамилий в данных нет», «менеджеры обозначены кодами» — неправда: ФИО в справочнике есть, их показывает код (07, п.2)
NO_NAMES_CLAIM = re.compile(
    r"фамили\w*[^.\n]{0,40}?\bнет\b|обозначены\s+(?:только\s+)?кодами|(?:есть|видны)\s+только\s+коды",
    re.IGNORECASE,
)
RETRY_NAMES = (
    "ФИО менеджеров в справочнике есть — их показывает человеку код вместо manager#КОД; по фамилии менеджера ищет "
    "код до тебя. Не пиши, что фамилий нет или что менеджеры обозначены кодами. Называй менеджеров manager#КОД."
)


# Пометка рода для модели не должна попасть к человеку (08, п.3): «Шаблонова А.С. (ж)»
GENDER_MARK = re.compile(
    r"\s*\((?:ж|м|жен\.?|муж\.?|женский(?:\s+род)?|мужской(?:\s+род)?|род:\s*\w+)\)", re.IGNORECASE
)
# Модель пересказывает строку кода «плана по менеджерам нет» (08, п.4)
PLAN_MGR_SAID = re.compile(
    r"план\w*[^.\n]{0,60}?(?:по\s+менеджер|менеджер\w*)[^.\n]{0,60}?(?:нет|не\s+(?:задан|ведётся|ведется|ставится))|"
    r"по\s+менеджерам\s+план\w*[^.\n]{0,30}?нет",
    re.IGNORECASE,
)


FORMAT_SAID = re.compile(r"долей|доли\s+вместо|смена\s+формата|формат\w*\s+записи", re.IGNORECASE)


SEASON_SAID = re.compile(r"(?<![а-яё])сезон", re.IGNORECASE)
_PCT_IN = re.compile(r"\d\s*%")


def _pct_ru(v: float) -> str:
    return f"{v:+.1f}".replace(".", ",").replace("-", "−")


def season_with_number(text: str, payloads: list[dict[str, Any]]) -> str:
    """«Часть спада сезонная» — только с числом (задание 15, п.4): предложение о сезоне без процента вырезается;
    если в расчёте есть тот же переход годом раньше — строку с обоими числами пишет код."""
    bare = [
        m.group(0)
        for line in text.splitlines()
        for m in _SENTENCE.finditer(line)
        if SEASON_SAID.search(m.group(0)) and not _PCT_IN.search(m.group(0))
    ]
    if not bare:
        return text
    kept = "\n".join(
        "".join(m.group(0) for m in _SENTENCE.finditer(line) if m.group(0) not in bare).strip() or ""
        if SEASON_SAID.search(line)
        else line
        for line in text.splitlines()
    )
    kept = re.sub(r"\n{3,}", "\n\n", kept).strip()
    sea = next((p["seasonal"] for p in payloads if p.get("seasonal")), None)
    if sea and sea.get("change_pct_per_month") is not None and sea.get("now_change_pct_per_month") is not None:
        was, now = sea["change_pct_per_month"], sea["now_change_pct_per_month"]
        if was * now < 0 or (was == 0 and now != 0):
            tail = f" — сезон этот {'спад' if now < 0 else 'рост'} не объясняет."  # год назад шло в другую сторону
        elif abs(now) > abs(was):
            tail = " — сезоном объясняется только эта часть, остальное — не сезон."
        else:
            tail = "."
        line = f"Сезонность: год назад тот же переход давал {_pct_ru(was)} % в месяц, сейчас {_pct_ru(now)} %{tail}"
        kept = kept + "\n\n" + line
    return kept


def cut_sentences(text: str, pattern: re.Pattern[str]) -> str:
    """Вырезать предложения, где есть pattern (строку с той же мыслью пишет код)."""
    out_lines = []
    for line in text.splitlines():
        if not pattern.search(line):
            out_lines.append(line)
            continue
        kept = "".join(m.group(0) for m in _SENTENCE.finditer(line) if not pattern.search(m.group(0))).strip()
        if kept:
            out_lines.append(kept)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()


def cut_checker_talk(text: str) -> str:
    """Предложения, обращённые к проверке, — вырезаются, если повтор их не убрал (07, п.1, D-63)."""
    out_lines = []
    for line in text.splitlines():
        kept = "".join(m.group(0) for m in _SENTENCE.finditer(line) if not CHECKER_TALK.search(m.group(0)))
        if kept.strip() or not line.strip():
            out_lines.append(kept.strip() if CHECKER_TALK.search(line) else line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()


def technical_names(text: str) -> list[str]:
    """Идентификаторы с «_», «.» или «#» вне чисел и псевдонимов клиентов/менеджеров с кодом."""
    return sorted(
        {
            m.group(0)
            for m in _TECH.finditer(text)
            if not m.group(0).startswith(("client#", "manager#")) or m.group(0).endswith(("КОД", "ID", "…", "..."))
        }
    )


def unconfirmed_no_data(text: str, payloads: list[dict[str, Any]]) -> str | None:
    """Ответ говорит «в данных нет», а ни один исход инструмента этого не подтверждает."""
    m = NO_DATA_CLAIM.search(text)
    if not m:
        return None
    if any(p.get("outcome") in ("no_entity", "no_rows") for p in payloads):
        return None
    if any(c.startswith(GAP_PREFIX) for p in payloads for c in p.get("caveats", [])):
        return None
    return m.group(0)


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
    trace: list[str] = field(default_factory=list)  # шаги ответа: что реально посчитано, пишет код (D-41)
    steps: int = 0
    seconds: float = 0.0
    cost_rub: float = 0.0
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_RUB_IN_TEXT = re.compile(r"(\d[\d\u00a0 ]*(?:[.,]\d+)?)\s*₽")


def major_caveats(caveats: list[str], total: float) -> list[str]:
    """П-9 (D-53, D-58): в модель — оговорки дороже порога доли итога и обязательные; мелкие — только в паспорте
    человеку («Считал так»). Сумма оговорки — наибольшее число с «₽» в её тексте; без суммы — оставляем."""
    threshold = load_dictionaries().caveat_min_share * abs(total)
    out = []
    for c in caveats:
        if c.startswith((*MUST_MENTION, NOT_FOUND_PREFIX, SPIKE_PREFIX)):
            out.append(c)
            continue
        sums = [float(m.replace("\u00a0", "").replace(" ", "").replace(",", ".")) for m in _RUB_IN_TEXT.findall(c)]
        if not sums or not total or max(sums) >= threshold:
            out.append(c)
    return out


_PLAN_WORD = re.compile(r"(?<![а-яё])план\w*", re.IGNORECASE)
_MANAGER_WORD = re.compile(r"(?<![а-яё])менеджер\w*", re.IGNORECASE)
PLAN_BY_MANAGER_LINE = (
    "Плана по менеджерам в данных нет: план задан только по регионам и категориям; по менеджерам — изменение к "
    "прошлому периоду."
)
PLAN_BY_MANAGER_HINT = (
    "Вопрос связывает план и менеджеров. Плана по менеджерам нет (только регионы и категории) — строку об этом код "
    "уже добавил. Выполнение плана покажи по региону (plan_fact), а по менеджерам — изменение к прошлому периоду "
    "такой же длины (compare_revenue by=manager) и назови, к какому периоду."
)
_PERIOD_WORDS = re.compile(
    r"\b(?:19|20)\d{2}\b|(?<![а-яё])(?:прошл|позапрошл|прошедш|предыдущ|эт|текущ|следующ)\w*\s+(?:год|месяц|квартал)|"
    r"(?<![а-яё])(?:январ|феврал|март|апрел|ма[йяе]|июн|июл|август|сентябр|октябр|ноябр|декабр)\w*|квартал",
    re.IGNORECASE,
)
_TAIL_WORDS = re.compile(r"остальн|прочи[ехм]|ещё\s+\d|еще\s+\d", re.IGNORECASE)


def tail_line(text: str, payloads: list[dict[str, Any]]) -> str | None:
    """П-6 (D-58): ответ по разбивке должен сходиться с итогом. Группы, которых модель не назвала, — одной строкой
    от кода: «Остальные: 3 группы на 92 тыс. ₽ (1,4 % итога), из них без менеджера 46 тыс. ₽»."""
    if _TAIL_WORDS.search(text):
        return None
    main = next(
        (p for p in reversed(payloads) if "tool" not in p and len(p.get("by") or []) == 1 and p.get("rows")), None
    )
    if not main or not main.get("total"):
        return None
    dim = main["by"][0]
    rest = [r for r in main["rows"] if str(r.get(dim)) not in text or r.get(dim) == OTHER_GROUP]
    if not rest:
        return None
    groups = sum(int(r.get("groups_merged") or 1) for r in rest)
    amount = sum(float(r.get("revenue") or 0) for r in rest)
    if amount <= 0:
        return None
    word = (
        "группа"
        if groups % 10 == 1 and groups % 100 != 11
        else ("группы" if 2 <= groups % 10 <= 4 and not 12 <= groups % 100 <= 14 else "групп")
    )
    line = f"Остальные: {groups} {word} на {_rub_text(amount)} ₽ ({_pct_text(amount / main['total'])} % итога)"
    nobody = sum(float(r.get("revenue") or 0) for r in rest if str(r.get(dim, "")).endswith("#?"))
    if nobody:
        line += f", из них без менеджера {_rub_text(nobody)} ₽"
    return line + "."


def _rub_text(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ")


def _pct_text(share: float) -> str:
    return f"{share * 100:.1f}".replace(".", ",")


PLAN_WORDS = re.compile(r"план|выполн|успе[вюетл]|прогноз|темп|реальн", re.IGNORECASE)
FUTURE_PLAN_HINT = (
    "Месяц вопроса — {month}: он после конца данных, факта ещё нет, но план на него есть. Вызови plan_fact за {month}: "
    "он даст план, прогноз по темпу последних 28 дней (forecast, forecast_pct, on_track) и тот же месяц прошлого года "
    "(ya_fact, plan_vs_ya_pct). Допущение первой строкой напишет код — не повторяй его."
)


def future_plan_month(question: str, assumption: MonthAssumption | None) -> str | None:
    """«Ноябрь выполним?», «план на ноябрь реальный?» при данных по октябрь: месяц без года после конца данных,
    на который есть план, — это план этого года (задание 11, п.2), а не тот же месяц прошлого года."""
    if not assumption or not assumption.absent or assumption.kind != "month" or not PLAN_WORDS.search(question):
        return None
    from kp_analyst.metrics.plan_fact import plan_months

    months = plan_months()
    return assumption.absent if assumption.absent in months else None


CAN_DO = (
    "Могу посчитать: выручку и её изменение по регионам, категориям, каналам, товарам, клиентам и менеджерам "
    "(по месяцам и по дням), выполнение плана, возвраты, скидки, клиентов, тоннаж, концентрацию, полноту выгрузки."
)
NO_TOOL_TEXT = "Подходящего расчёта для этого вопроса у меня нет — ничего не считал, чтобы не выдумывать. " + CAN_DO
COMPUTED_WORDS = re.compile(
    r"выручк|продаж|продал|наторгов|план|возврат|клиент|менеджер|тоннаж|вес|оборот|заказ|чек", re.IGNORECASE
)


# «Самара в минусе?», «кто отстаёт?», «проседаем?» без мерки — не только месяц к месяцу (задание 12, п.1)
STANDING_WORDS = re.compile(
    r"в\s+минус|в\s+плюс|отста[её]|отстаю|просел|проседа|как\s+(?:у\s+\w+\s+)?дела", re.IGNORECASE
)
MEASURE_WORDS = re.compile(
    r"к\s+прошл|по\s+сравнению|чем\s+в|план|год\s+назад|к\s+году|к\s+сентябр|к\s+октябр", re.IGNORECASE
)
STANDING_HINT = (
    "В вопросе «в минусе / отстаёт / проседает» без мерки. Оцени тремя мерками: выполнение плана месяца к "
    "последнему дню данных (plan_fact с date_to, за вычетом возвратов), к тому же периоду прошлого года и к прошлому "
    "месяцу. Если по одной мерке «нет», а по другой «да» — назови все три, первой — план."
)


WHY_OR_PERIOD = re.compile(
    r"почему|из-за\s+чего|отчего|за\s+сч[её]т|\bс\s+(?:лета|весны|осени|зимы|начала|январ|феврал|март|апрел|ма[яй]|июн|июл"
    r"|август|сентябр|октябр|ноябр|декабр)",
    re.IGNORECASE,
)


# «мои клиенты», «мои менеджеры» (задание 13, п.6): город пользователя — из выбора в интерфейсе / параметра city
MINE_WORDS = re.compile(
    r"(?<![а-яё])(?:мо[иийяеё]|моих|моим|моими|моего|моей|моему|моём|моем)(?![а-яё])", re.IGNORECASE
)
MINE_HINT = (
    "«Мои» в вопросе — филиал пользователя: {city}. Считай с фильтром region = {city} и назови это в «Понял как»."
)
MINE_NO_CITY = "«Мои» — город не выбран: считаю по всем филиалам. Выберите свой город вверху страницы."
CITY_HINT = (
    "Город пользователя (выбран в интерфейсе): {city}. Другой город в вопросе не назван — считай с фильтром "
    "region = {city} в любом инструменте и назови это в «Понял как»."
)
# Вопрос о всех филиалах сразу — выбранный город его не сужает (задание 15, п.1)
CROSS_REGION = re.compile(
    r"(?<![а-яё])(?:по\s+(?:регион|филиал|город)|(?:все|всех|всем|каждо\w*|разных)\s+(?:регион|филиал|город)"
    r"|(?:между|сравни\w*)\s+(?:регион|филиал|город)|компани|в\s+целом|по\s+стране|итого?\s+по\s+всем)",
    re.IGNORECASE,
)


def city_scope(question: str, city: str | None, region_words: set[str]) -> str | None:
    """Город из интерфейса — срез любого расчёта, если вопрос не о другом городе и не о всех филиалах.
    «Мои» — всегда по выбранному городу."""
    if not city:
        return None
    if MINE_WORDS.search(question):
        return city
    if CROSS_REGION.search(question) or set(tokens(question)) & region_words:
        return None
    return city


def _has_region_filter(tool: dict[str, Any]) -> bool:
    props = tool["function"]["parameters"]["properties"]
    flt = props.get("filters") or {}
    return "region" in (flt.get("properties") or {})


REGION_TOOLS = {t["function"]["name"] for t in TOOLS if _has_region_filter(t)}


GROUP_REF = re.compile(r"(?<![а-яё])(?:этом|этого|этому|это|них|ними|им|их|этих|этим)(?![а-яё])", re.IGNORECASE)
PERSON_REF = re.compile(r"(?<![а-яё])(?:её|ее|его|ей|ему|она|он)(?![а-яё])", re.IGNORECASE)


def standing_question(question: str) -> bool:
    """«Самара в минусе?» — да; «Почему Самара с лета просела?» — нет: это разбор причины за названный период."""
    return (
        bool(STANDING_WORDS.search(question))
        and not MEASURE_WORDS.search(question)
        and not WHY_OR_PERIOD.search(question)
    )


def not_computed_refusal(question: str) -> str | None:
    """Вопрос только о показателе, который не считается (скидка, цена за единицу, маржа), — отказ сразу, с полями
    выгрузки и «что могу» (задание 12, п.1: раньше модель перебирала инструменты до лимита)."""
    if COMPUTED_WORDS.search(question):
        return None  # в вопросе есть и то, что считаем, — решает модель
    hits = [(k, v) for k, v in load_dictionaries().not_computed.items() if re.search(k, question, re.IGNORECASE)]
    if not hits:
        return None
    return "Понял как: показатель, который я пока не считаю.\n\n" + " ".join(v for _k, v in hits) + " " + CAN_DO


# «Что мне важно знать, а я не спросил?», «на что обратить внимание?», «что странного в цифрах?» — открытый вопрос
# директора: отвечаем тремя главными пунктами сводки недели, а не переспросом (задание 11, п.3)
OPEN_QUESTION = re.compile(
    r"(?:что|о\s+ч[её]м)[^?.!]{0,40}(?:важно|надо|нужно|стоит|следует)[^?.!]{0,20}знать"
    r"|на\s+что[^?.!]{0,25}(?:обратить|посмотреть)[^?.!]{0,10}внимани"
    r"|что[^?.!]{0,20}(?:странн|необычн|подозрительн)[^?.!]{0,30}(?:цифр|данн|продаж|выручк)"
    r"|а\s+я\s+не\s+спросил|что\s+(?:сейчас\s+)?главное|какие\s+(?:сейчас\s+)?риски",
    re.IGNORECASE,
)
ODD_WORDS = re.compile(r"странн|необычн|подозрительн", re.IGNORECASE)


def _md_block(md: str, title: str) -> list[str]:
    lines = md.splitlines()
    for i, x in enumerate(lines):
        if x.startswith(f"**{title}"):
            out = [x]
            for y in lines[i + 1 :]:
                if not y.strip() or (y.startswith("**") and not y.startswith("**" + title)):
                    break
                out.append(y)
            return out
    return []


def weekly_brief(question: str) -> AskResult | None:
    """Короткая форма сводки недели: три главных пункта (их выбирает код), для «странного» — возвраты и проблемы
    данных. Числа — из сводки, она же проверяет их; модель не вызывается."""
    from kp_analyst.summary.build import build_summary

    try:
        r = build_summary(None, use_llm=False)
    except (QueryError, ValueError, sqlite3.Error):
        return None
    md = r["markdown"]
    head = md.splitlines()[0].strip("*").split("**")[0]
    parts = [f"Понял как: открытый вопрос — отвечаю главным из сводки недели ({head.lower()}).", ""]
    parts += _md_block(md, "Главное")
    if ODD_WORDS.search(question):
        for title in ("Возвраты", "Проблемы данных"):
            block = _md_block(md, title)
            if block:
                parts += ["", *block]
    parts += [
        "",
        "Полная сводка — кнопкой «Сводка недели»: план к дате, изменения недели, клиенты, менеджеры, возвраты.",
    ]
    return AskResult(
        "",
        "ok",
        "\n".join(parts),
        [x["passport"] for x in r.get("passports_full", [])],
        trace=["Сводка недели: три главных пункта выбраны кодом по деньгам и срочности (D-71)"],
    )


def tool_payload(result: QueryResult) -> dict[str, Any]:
    """Что уходит в LLM: агрегаты, доли и смысловая часть паспорта. SQL и хэши — только человеку."""
    rows = []
    for row in result.rows:
        r = dict(row)
        if result.by and result.total:
            r["share_pct"] = round(r["revenue"] / result.total * 100, 1)
        rows.append(r)
    p = result.passport
    if result.outcome == "no_entity":
        # Такого значения нет в данных: итога нет вовсе (не 0 ₽), есть список того, что есть (D-40)
        return {
            "outcome": "no_entity",
            "metric": result.metric,
            "filters": p.filters,
            "period": p.period,
            "data_coverage": p.data_coverage,
            # только «не найдено»: оговорки про срез, которого нет, вводят в заблуждение («может относиться к Перми»)
            "caveats": [c for c in p.caveats if c.startswith(NOT_FOUND_PREFIX)],
            "known": p.known,
        }
    return {
        "outcome": result.outcome,
        "metric": result.metric,
        "unit": result.unit,
        "total": result.total,
        "lines": result.lines,
        "by": result.by,
        "rows": rows,
        **({"concentration": result.concentration} if result.concentration else {}),
        "formula": p.formula,
        "filters": p.filters,
        "period": p.period,
        "data_coverage": p.data_coverage,
        "caveats": major_caveats(p.caveats, result.total),
        **(
            {
                "returns": {
                    k: p.returns[k]
                    for k in ("amount", "count", "pct_of_revenue", "by_reason", "basis", "note")
                    if k in p.returns
                }
            }
            if p.returns.get("amount") is not None
            else {}  # для когорты возвраты не считаются (D-38) — поля нет, чтобы модель не писала «не заполнены»
        ),
        "estimates": p.estimates,
        "clients": result.clients,
        "orders": result.orders,
        **(
            {
                "avg_check": round(result.total / result.orders, 2),
                "avg_per_client": round(result.total / result.clients, 2) if result.clients else None,
            }
            if result.orders
            else {}
        ),
        "cohort": p.cohort,
        "managers": p.managers,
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

CONTEXT_KEYS = {
    "metric",
    "filters",
    "month_from",
    "month_to",
    "date_from",
    "date_to",
    "by",
    "compare",
    "cohort",
    "focus",
}
COMPARE_KEYS = ("a_from", "a_to", "b_from", "b_to")
_MAX_CONTEXT_VALUES = 10
_MAX_CONTEXT_VALUE_LEN = 80


CONTEXT_DROPPED = "Предыдущий вопрос не учтён"


class ContextError(ValueError):
    """Контекст прошлого ответа не прошёл проверку."""


def _month_ok(v: Any) -> bool:
    return v is None or (isinstance(v, str) and len(v) == 7 and v[4] == "-" and (v[:4] + v[5:]).isdigit())


def _date_ok(v: Any) -> bool:
    if v is None:
        return True
    try:
        return isinstance(v, str) and len(v) == 10 and dt.date.fromisoformat(v).isoformat() == v
    except ValueError:
        return False


def clean_context(ctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """Контекст приходит от клиента — проверяем по белому списку, лишнего в модель не передаём."""
    if not ctx:
        return None
    extra = set(ctx) - CONTEXT_KEYS
    if extra:
        raise ContextError(f"лишние поля контекста: {', '.join(sorted(extra))}")
    metric = ctx.get("metric", "revenue")
    if metric not in CONTEXT_METRICS:
        raise ContextError(f"в контексте неизвестная метрика: {str(metric)[:40]}")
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
    if not (_date_ok(ctx.get("date_from")) and _date_ok(ctx.get("date_to"))):
        raise ContextError("даты контекста — ГГГГ-ММ-ДД")
    out: dict[str, Any] = {
        "metric": metric,
        "filters": filters,
        "month_from": ctx.get("month_from"),
        "month_to": ctx.get("month_to"),
        **{k: ctx[k] for k in ("date_from", "date_to") if ctx.get(k)},
        "by": by,
    }
    cmp = ctx.get("compare")
    if cmp is not None:
        if (
            not isinstance(cmp, dict)
            or set(cmp) != set(COMPARE_KEYS)
            or not all(_month_ok(cmp[k]) or _date_ok(cmp[k]) for k in cmp)
        ):
            raise ContextError("сравнение в контексте: a_from, a_to, b_from, b_to — ГГГГ-ММ")
        out["compare"] = {k: cmp[k] for k in COMPARE_KEYS}
    coh = ctx.get("cohort")
    if coh is not None:
        try:
            out["cohort"] = Cohort.parse(coh).as_dict()  # type: ignore[union-attr]
        except (QueryError, AttributeError) as exc:
            raise ContextError(f"когорта в контексте не принята: {exc}") from exc
    focus = ctx.get("focus")
    if focus is not None:
        ok = isinstance(focus, dict) and len(focus) <= 2 and all(k in DIMENSIONS or k == "share_pct" for k in focus)
        if not ok or not all(
            isinstance(v, str | int | float) and len(str(v)) <= _MAX_CONTEXT_VALUE_LEN for v in focus.values()
        ):
            raise ContextError("focus контекста не принят")
        out["focus"] = dict(focus)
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
            **({"cohort": passport["cohort"]} if passport.get("cohort") else {}),
            **(
                {"focus": passport["top_decline"]} if passport.get("top_decline") and not passport.get("cohort") else {}
            ),
        }
    return {
        "metric": passport.get("metric", "revenue"),
        "filters": passport.get("filters") or {},
        "month_from": p.get("month_from"),
        "month_to": p.get("month_to"),
        **({"date_from": p["date_from"]} if p.get("date_from") else {}),
        **({"date_to": p["date_to"]} if p.get("date_to") else {}),
        "by": passport.get("by") or [],
        **({"cohort": passport["cohort"]} if passport.get("cohort") else {}),
    }


def _day_text(d: str) -> str:
    return f"{d[8:10]}.{d[5:7]}.{d[:4]}"


def _month_text(ym: str) -> str:
    return f"{MONTH_NAMES[int(ym[5:7])]} {ym[:4]}"


_BY_TEXT = {
    "month": "месяцам",
    "region": "регионам",
    "warehouse": "складам",
    "category": "категориям",
    "reason": "причинам",
    "channel": "каналам",
    "client": "клиентам",
    "manager": "менеджерам",
    "crm_manager": "менеджерам в CRM",
}
METRIC_TEXT = {
    "revenue": "выручка",
    "plan_fact": "выполнение плана",
    "clients": "число клиентов",
    "managers": "менеджеры",
    "returns": "возвраты",
    "tonnage": "тоннаж",
    "completeness": "полнота выгрузки",
    "discount": "скидка",
}
# Метрики, которые может вернуть инструмент, — и только они допустимы в контексте разговора (Б-1, D-52)
CONTEXT_METRICS = frozenset(METRIC_TEXT)
_FILTER_TEXT = {
    "warehouse": "склад",
    "category": "категория",
    "reason": "причина",
    "channel": "канал",
    "client": "клиент",
    "manager": "менеджер",
    "crm_manager": "менеджер в CRM",
    "month": "месяц",
}


def _range_text(mf: str, mt: str) -> str:
    if len(mf) == 10:  # периоды днями (сравнение недель)
        return f"{_day_text(mf)}–{_day_text(mt)}"
    if mf == mt:
        return _month_text(mf)
    if mf[:4] == mt[:4]:
        return f"{MONTH_NAMES[int(mf[5:7])]} — {_month_text(mt)}"
    return f"{_month_text(mf)} — {_month_text(mt)}"


_OUTCOME_TEXT = {"no_entity": "такого значения нет в данных", "no_rows": "за период строк нет"}


def trace_line(passport: dict[str, Any]) -> str:
    """Шаг ответа одной строкой — из паспорта реального вызова, не со слов модели (D-41)."""
    what = understood_text(understood_from(passport)).removeprefix("Понял как: ")
    outcome = passport.get("outcome")
    if outcome != "ok":
        return f"{what} → {_OUTCOME_TEXT.get(str(outcome), str(outcome))}"
    total = passport.get("total")
    rub = f"{total:,.2f}".replace(",", " ").replace(".", ",") if isinstance(total, int | float) else "—"
    label = "в среднем за месяц" if passport.get("total_per_month") else ""
    if passport.get("metric") == "tonnage":
        return f"{what} → {str(passport.get('total')).replace('.', ',')} т"
    if passport.get("metric") == "returns":
        return f"{what} → {rub} ₽"
    if passport.get("metric") == "managers":
        return f"{what} → работают по справочнику: {passport.get('total')}"
    if passport.get("metric") == "clients":
        return f"{what} → активных по признаку CRM: {passport.get('total')}"
    if passport.get("metric") == "plan_fact":
        plan = passport.get("plan")
        prub = f"{plan:,.2f}".replace(",", " ").replace(".", ",") if isinstance(plan, int | float) else "—"
        return f"{what} → факт {rub} ₽ из плана {prub} ₽ ({str(passport.get('pct')).replace('.', ',')} %)"
    if passport.get("metric") == "revenue_change":
        return f"{what} → изменение {rub} ₽" + (f" ({label})" if label else "")
    return f"{what} → {rub} ₽"


def understood_text(u: dict[str, Any]) -> str:
    """«Понял как: Казань, февраль 2026, выручка» — из того, что реально посчитано."""
    f = u.get("filters") or {}
    parts = [", ".join(f["region"]) if f.get("region") else "все регионы"]
    parts += [f"{_FILTER_TEXT.get(d, d)} {', '.join(v)}" for d, v in f.items() if d not in ("region", "month")]
    coh = u.get("cohort")
    if coh:
        when = _range_text(coh["month_from"], coh["month_to"])
        if set(coh["filters"]) == {"manager"}:
            parts.append(f"клиенты {', '.join(coh['filters']['manager'])} (покупали в {when})")
        else:
            who = ", ".join(f"{_FILTER_TEXT.get(d, d)} {', '.join(v)}" for d, v in coh["filters"].items())
            parts.append(f"клиенты среза «{who}» (покупали в {when})")
    mf, mt = u.get("month_from"), u.get("month_to")
    cmp = u.get("compare")
    if cmp:
        a, b = _range_text(cmp["a_from"], cmp["a_to"]), _range_text(cmp["b_from"], cmp["b_to"])
        by = f" по {', '.join(_BY_TEXT.get(x, x) for x in u['by'])}" if u.get("by") else ""
        return "Понял как: " + ", ".join([*parts, f"изменение выручки: {a} → {b}{by}"])
    df, dto = u.get("date_from"), u.get("date_to")
    if df or dto:  # по датам (I-16): неделя, месяц к дате
        if df and dto:
            parts.append(f"{_day_text(df)}–{_day_text(dto)}")
        else:
            parts.append(
                f"с {_day_text(df)}" if df else f"{_month_text(mf or (dto or '')[:7])} к {_day_text(dto or '')}"
            )
    elif f.get("month"):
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
    label = METRIC_TEXT.get(str(u.get("metric") or "revenue"), "выручка")
    metric = label + (f" по {', '.join(_BY_TEXT.get(b, b) for b in u['by'])}" if u.get("by") else "")
    parts.append(metric)
    return "Понял как: " + ", ".join(parts)


def context_message(ctx: dict[str, Any]) -> str:
    return (
        "Контекст прошлого вопроса в этом разговоре (как он был понят и посчитан): "
        + json.dumps(ctx, ensure_ascii=False)
        + ". Если новый вопрос — уточнение, меняй только то, что в нём названо."
    )


def _primary(
    passports: list[dict[str, Any]], assumption: MonthAssumption | None, rel: RelativePeriod | None = None
) -> dict[str, Any] | None:
    if rel:  # «прошлый месяц» — главный расчёт тот, что за этот период (последний такой — после повтора)
        for cand in reversed(passports):
            period: dict[str, Any] = cand.get("period") or {}
            if period.get("month_to") == rel.month_to and cand.get("outcome") == "ok":
                return dict(cand)
    if assumption:
        for p in passports:
            if (p.get("period") or {}).get("month_from") == assumption.first_month:
                return p
    compared = [p for p in passports if p.get("periods") and p.get("outcome") == "ok"]
    if compared:
        # сравнение — главный расчёт ответа; из нескольких — то, где падение сосредоточено сильнее всего:
        # оно и есть «главная причина», к ней относится «её/его» в следующем вопросе (D-38)
        return max(compared, key=lambda p: (p.get("top_decline") or {}).get("share_pct") or 0)
    return next((p for p in passports if p.get("outcome") == "ok"), passports[0] if passports else None)


_INLINE_UNDERSTOOD = re.compile(r"\s*Понял как:[^\n]*", re.IGNORECASE)
# «Понял как: …» и в той же строке после конца предложения — уже ответ (с заглавной буквы или числа)
_UNDERSTOOD_THEN_ANSWER = re.compile(r"Понял как:[^\n]*?[.!]\s+(?=[А-ЯЁA-Z0-9])", re.IGNORECASE)


def with_understood_line(answer: str, line: str | None) -> str:
    """Первая строка ответа — «Понял как: …». Если посчитано по данным, строку пишет код (её нельзя «перепутать»)."""
    lines = answer.splitlines()
    if line:
        # строку «Понял как» пишет код; модельная — и в начале строки, и посреди неё (П-18) — убирается
        # если модель продолжила ту же строку ответом («Понял как: …, март 2026. 8,43 млн ₽.»), ответ остаётся (I-20)
        kept = []
        for x in lines:
            if x.strip().lower().startswith("понял как"):
                rest = _UNDERSTOOD_THEN_ANSWER.match(x.strip())
                if not rest:
                    continue
                x = x.strip()[rest.end() :]
            kept.append(_INLINE_UNDERSTOOD.sub("", x).rstrip())
        return line + "\n\n" + "\n".join(kept).strip()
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


def tool_args(arguments: str | dict[str, Any] | None) -> Any:
    """Аргументы вызова инструмента. Пустые значения фильтров («склад: ''») отбрасываются: фильтр без значения
    ничего не выбирает, а не «ничего не найдено» (так заполняют необязательные поля младшие модели, I-20)."""
    args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    flt = args.get("filters") if isinstance(args, dict) else None
    if isinstance(flt, dict):
        clean: dict[str, Any] = {}
        for dim, v in flt.items():
            if isinstance(v, list):
                v = [x for x in v if x is not None and str(x).strip()]
            if v is None or v == [] or (isinstance(v, str) and not v.strip()):
                continue
            clean[dim] = v
        args["filters"] = clean
    return args


def run_compare(arguments: str | dict[str, Any] | None) -> CompareResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"by", "a_from", "a_to", "b_from", "b_to", "filters", "limit", "cohort"}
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
        cohort=args.get("cohort") or None,
    )


def compare_payload(r: CompareResult) -> dict[str, Any]:
    """Что уходит в LLM из сравнения: итоги периодов, изменение, разбивка, оговорки обоих периодов."""
    caveats = major_caveats(
        list(dict.fromkeys([*r.a.passport.caveats, *r.b.passport.caveats])), max(r.a.total, r.b.total)
    )
    if r.outcome == "no_entity":
        return {
            "tool": COMPARE_TOOL,
            "outcome": "no_entity",
            "filters": r.passport["filters"],
            "caveats": [c for c in caveats if c.startswith(NOT_FOUND_PREFIX)],
            "known": r.a.passport.known,
        }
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
        "months_a": r.months_a,
        "months_b": r.months_b,
        "per_month": r.per_month,
        "clients_a": r.a.clients,
        "clients_b": r.b.clients,
        "cohort": r.passport["cohort"],
        "managers": r.passport["managers"],
        "decline": r.decline,
        "growth": r.growth,
        "rows": r.rows,
        "lost": r.lost,
        **({"year_ago": r.year_ago} if r.year_ago else {}),
        **({"seasonal": r.seasonal} if r.seasonal else {}),
        "new": r.new,
        "formula": r.passport["formula"],
        "filters": r.passport["filters"],
        "data_coverage": r.passport["data_coverage"],
        "caveats": caveats,
        "estimates": [*r.a.passport.estimates, *r.b.passport.estimates],
        **(
            {
                "returns_a": {k: r.a.passport.returns.get(k) for k in ("amount", "count")},
                "returns_b": {k: r.b.passport.returns.get(k) for k in ("amount", "count")},
            }
            if r.a.passport.returns.get("amount") is not None
            else {}
        ),
    }


def run_plan_fact(arguments: str | dict[str, Any] | None) -> PlanFactResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"by", "filters", "month_from", "month_to", "date_to"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    by = args.get("by") or "region"
    return plan_fact(
        filters=args.get("filters") or None,
        by=None if by == "total" else str(by),
        month_from=args.get("month_from") or None,
        month_to=args.get("month_to") or None,
        date_to=args.get("date_to") or None,
    )


def run_tonnage(arguments: str | dict[str, Any] | None) -> TonnageResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"by", "filters", "month_from", "month_to"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    return tonnage(
        filters=args.get("filters") or None,
        by=args.get("by") or None,
        month_from=args.get("month_from") or None,
        month_to=args.get("month_to") or None,
    )


def run_returns(arguments: str | dict[str, Any] | None) -> ReturnsResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"by", "filters", "month_from", "month_to", "limit", "date_from", "date_to"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    return returns_breakdown(
        filters=args.get("filters") or None,
        by=args.get("by") or None,
        month_from=args.get("month_from") or None,
        month_to=args.get("month_to") or None,
        limit=int(args.get("limit") or 20),
        date_from=args.get("date_from") or None,
        date_to=args.get("date_to") or None,
    )


def run_managers(arguments: str | dict[str, Any] | None) -> ManagersResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"filters"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    return list_managers(filters=args.get("filters") or None)


def run_clients(arguments: str | dict[str, Any] | None) -> ClientsResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"filters", "windows", "month_from", "month_to"}
    if unknown:
        raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
    return count_clients(
        filters=args.get("filters") or None,
        windows=args.get("windows") or None,
        month_from=args.get("month_from") or None,
        month_to=args.get("month_to") or None,
    )


def plan_passport_empty(pf: PlanFactResult) -> dict[str, Any]:
    """Паспорт план-факта без расчёта (нет плана, нет такого региона, нет факта) — для шага ответа."""
    return {
        "metric": "plan_fact",
        "outcome": pf.outcome,
        "filters": pf.filters,
        "by": [pf.by] if pf.by else [],
        "period": pf.period,
        "plan_coverage": pf.plan_coverage,
        "caveats": pf.caveats,
    }


def run_tool(arguments: str | dict[str, Any] | None) -> QueryResult:
    args = tool_args(arguments)
    if not isinstance(args, dict):
        raise QueryError("аргументы инструмента — объект")
    unknown = set(args) - {"filters", "by", "month_from", "month_to", "limit", "cohort", "date_from", "date_to"}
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
        cohort=args.get("cohort") or None,
        date_from=args.get("date_from") or None,
        date_to=args.get("date_to") or None,
    )


def data_last_date() -> str | None:
    """Последний день продаж в выгрузке (ГГГГ-ММ-ДД) — для «выгрузка до …»."""
    db = clean_db_path()
    if not db.exists():
        return None
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT MAX(order_date) FROM sales").fetchone()
    finally:
        conn.close()
    return str(row[0]) if row and row[0] else None


def data_coverage() -> tuple[str | None, str | None]:
    """Первый и последний месяц продаж — прямым запросом (полный расчёт выручки ради этого стоил ~2,7 с, П-10)."""
    db = clean_db_path()
    if not db.exists():
        return None, None
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT MIN(month), MAX(month) FROM sales").fetchone()
    finally:
        conn.close()
    return (row[0], row[1]) if row else (None, None)


def _system_prompt(cov_from: str | None, cov_to: str | None) -> str:
    regions = sorted(set(load_dictionaries().regions.values()))
    coverage = f"с {cov_from} по {cov_to}" if cov_from else "неизвестно (нет clean.db)"
    catalog = render(load_catalog(clean_db_path())) or "неизвестно (clean.db собрана без каталога — `make build`)"
    return SYSTEM_PROMPT.format(regions=", ".join(regions), coverage=coverage, catalog=catalog, today=data_today())


def data_today() -> str:
    """«Сегодня» для данных — последний день выгрузки, одна дата на весь разговор (D-73); неделя — как в сводке."""
    last = data_last_date()
    if not last:
        return ""
    d = dt.date.fromisoformat(last)
    mon = d - dt.timedelta(days=d.weekday())
    sun = mon + dt.timedelta(days=6)
    days = (d - mon).days + 1
    prev_mon = mon - dt.timedelta(days=7)
    prev_same = prev_mon + dt.timedelta(days=days - 1)
    f = "%d.%m.%Y"
    prev_sun = prev_mon + dt.timedelta(days=6)
    week = (
        f"неделя данных — {mon:{f}}–{d:{f}} ({days} дн. из 7, неполная): с прошлой неделей сравнивай по тем же дням "
        f"({prev_mon:{f}}–{prev_same:{f}}), полная прошлая неделя — {prev_mon:{f}}–{prev_sun:{f}}"
        if d < sun
        else f"неделя данных — {mon:{f}}–{sun:{f}}, прошлая — {prev_mon:{f}}–{prev_sun:{f}}"
    )
    return (
        f"Последний день данных — {d:{f}}: «сегодня», «к сегодня», «на текущий момент», «текущий темп» в вопросах о "
        f"данных — это {d:{f}} (одна дата на весь разговор; план к дате — plan_fact с date_to={last}). Последняя "
        f"{week}."
    )


_PER_MONTH_TEXT = re.compile(r"\s*(?:₽|руб\.?|рублей)?\s*(?:в\s+месяц|/\s*мес\b|в\s+мес\.|ежемесячно)", re.IGNORECASE)
RETRY_PER_MONTH = (
    "«{num} в месяц» — это сумма за весь период, а не в месяц. Подпиши её как сумму за период или возьми значение "
    "в среднем за месяц (поля *_per_month)."
)


def _split_sources(payloads: list[dict[str, Any]]) -> tuple[list[float], list[float]]:
    """Числа результатов: в среднем за месяц (ключи с per_month) и все остальные."""
    pm: list[float] = []
    other: list[float] = []

    def walk(v: Any, key: str = "") -> None:
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, int | float):
            (pm if "per_month" in key else other).append(abs(float(v)))
        elif isinstance(v, dict):
            for k, x in v.items():
                walk(x, f"{key}.{k}" if "per_month" in key else str(k))
        elif isinstance(v, list | tuple):
            for x in v:
                walk(x, key)

    for p in payloads:
        walk(p)
    return pm, other


def _multi_month_total(payload: dict[str, Any]) -> bool:
    """Выручка за период длиннее месяца без разбивки по месяцам: её числа — суммы за период, не «в месяц»."""
    if payload.get("tool") or "total" not in payload or "month" in (payload.get("by") or []):
        return False
    period = payload.get("period") or {}
    m_from, m_to = period.get("month_from"), period.get("month_to")
    return not (m_from and m_to and m_from[:7] == m_to[:7])


def per_month_mislabel(text: str, payloads: list[dict[str, Any]]) -> str | None:
    """Число с подписью «в месяц», которое совпадает только с суммой за период (задание 13, п.7)."""
    pm, other = _split_sources(payloads)
    if not pm:
        # значений «в месяц» нет: «в месяц» у итога выручки за несколько месяцев — тоже ошибка (задание 15, п.2)
        multi = [p for p in payloads if _multi_month_total(p)]
        if not multi:
            return None
        _, pm_like = _split_sources(multi)
        _, single = _split_sources([p for p in payloads if not _multi_month_total(p)])
        pm, other = single, pm_like
    for n in extract_numbers(text):
        if not _PER_MONTH_TEXT.match(text[n.end : n.end + 16]):
            continue
        if unverified_numbers(n.raw, pm) and not unverified_numbers(n.raw, other):
            return n.raw
    return None


def answer_issues(
    text: str,
    payloads: list[dict[str, Any]],
    question: str,
    assumption: MonthAssumption | None,
    rel: RelativePeriod | None = None,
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
    if (
        any(p.get("outcome") == "no_entity" for p in payloads)
        and not any(p.get("outcome") == "ok" for p in payloads)
        and ZERO_RUB.search(text)
    ):
        prompts.append(RETRY_NO_ENTITY)
        issues.append("нет в данных, а ответ называет 0 ₽")
    fired = next((c for c in caveats if c.startswith(FIRED_PREFIX)), None)
    if fired and not re.search(r"увол", text, re.IGNORECASE):
        prompts.append(RETRY_FIRED.format(note=fired))
        issues.append("не сказано, что клиенты числятся за уволенным менеджером")
    unlabelled = estimate_unlabelled(text, payloads)
    if unlabelled:
        prompts.append(RETRY_ESTIMATE.format(num=unlabelled[0], formula=unlabelled[1]))
        issues.append("оценка названа как факт")
    if rel and not rel_period_counted(payloads, rel):
        prompts.append(RETRY_REL.format(phrase=rel.phrase, period=f"{rel.month_from}..{rel.month_to}"))
        issues.append(f"период «{rel.phrase}» посчитан не за {rel.month_from}..{rel.month_to}")
    talk = CHECKER_TALK.search(text)
    if talk:
        prompts.append(RETRY_TALK.format(phrase=talk.group(0)))
        issues.append(f"ответ обращается к проверке: «{talk.group(0)}»")
    names = NO_NAMES_CLAIM.search(text)
    if names:
        prompts.append(RETRY_NAMES)
        issues.append(f"ответ говорит, что фамилий нет: «{names.group(0)}»")
    tech = technical_names(text)
    if tech:
        prompts.append(RETRY_TECH.format(names=", ".join(tech[:5])))
        issues.append(f"технические имена в ответе: {', '.join(tech[:5])}")
    no_data = unconfirmed_no_data(text, payloads)
    if no_data:
        prompts.append(RETRY_NO_DATA.format(claim=no_data))
    wrong_unit = per_month_mislabel(text, payloads)
    if wrong_unit:
        prompts.append(RETRY_PER_MONTH.format(num=wrong_unit))
        issues.append(f"сумма за период подписана «в месяц»: {wrong_unit}")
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

    def ask(
        self,
        question: str,
        question_id: str | None = None,
        context: dict[str, Any] | None = None,
        city: str | None = None,
    ) -> AskResult:
        qid = question_id or uuid.uuid4().hex[:12]
        self._city = city.strip() if city and city.strip() else None
        self._scope: str | None = None
        started = self.clock()
        try:
            ctx = clean_context(context)
            dropped = None
        except ContextError as exc:
            # Непринятый контекст — не ошибка для человека (Б-1): отвечаем как на новый вопрос и говорим об этом.
            # В модель он не уходит.
            ctx, dropped = None, f"{CONTEXT_DROPPED} ({exc}) — отвечаю как на новый вопрос."
        result = self._ask(qid, question, ctx, started)
        if dropped:
            result.answer = dropped + "\n\n" + result.answer
        return result

    def _ask(self, qid: str, question: str, ctx: dict[str, Any] | None, started: float) -> AskResult:
        question = normalize_year_words(question)  # «в марте двадцать пятого» — 2025 (задание 13, п.4)
        refusal = not_computed_refusal(question)
        if refusal:
            return AskResult(
                qid,
                "ok",
                refusal,
                trace=["Показатель не считается: отказ кодом, без перебора инструментов (задание 12)"],
                seconds=round(self.clock() - started, 2),
                model=served_model(self.llm.provider_cfg),
            )
        if ctx is None and OPEN_QUESTION.search(question):
            brief = weekly_brief(question)
            if brief:
                brief.question_id = qid
                brief.seconds = round(self.clock() - started, 2)
                brief.model = served_model(self.llm.provider_cfg)
                return brief
        if ctx is not None and not inherits_context(question):
            # Полный самостоятельный вопрос — новый разговор: фильтры прошлого не подмешиваются (П-20, D-54)
            ctx = None
        if ctx is None and looks_like_followup(question):
            # «А по Казани?» без прошлого вопроса — переспрашиваем, а не гадаем; модель не нужна
            return AskResult(qid, "clarify", CLARIFY_TEXT, model=served_model(self.llm.provider_cfg))
        # Менеджер по фамилии (П-13, D-57): нет такой, но есть похожие — переспрос без модели; тёзки — подсказка
        index = entity_index()
        dicts = load_dictionaries()
        not_surnames = set(index.client_vocab) | known_word_forms(
            [*index.regions, *dicts.regions, *dicts.categories.values(), *dicts.channels.values()]
        )
        mres = resolve_manager(question, manager_index(), not_surnames)
        if mres.clarify:
            return AskResult(qid, "clarify", mres.clarify, model=served_model(self.llm.provider_cfg))
        manager_named = mres.question != question or mres.hint is not None
        question = mres.question
        # Названия городов и клиентов: другое написание → точное + допущение; несколько похожих → переспрос (D-40)
        res = resolve(question, index)
        if res.clarify:
            return AskResult(qid, "clarify", res.clarify, model=served_model(self.llm.provider_cfg))
        question = res.question
        cov_from, cov_to = data_coverage()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _system_prompt(cov_from, cov_to)},
            {"role": "user", "content": question},
        ]
        if ctx:
            # «на этом / на них теряем» — о событии или группе, а не об одном клиенте: focus (для «её/его») не даём,
            # иначе модель отвечала про главного падающего клиента вместо денег ушедших (задание 13, п.3)
            model_ctx = (
                {k: v for k, v in ctx.items() if k != "focus"}
                if GROUP_REF.search(question) and not PERSON_REF.search(question)
                else ctx
            )
            messages.append({"role": "system", "content": context_message(model_ctx)})
        if mres.hint:
            messages.append({"role": "system", "content": mres.hint})
        plan_by_manager = bool(_PLAN_WORD.search(question) and (_MANAGER_WORD.search(question) or manager_named))
        if plan_by_manager:
            # плана по менеджерам нет (П-17, 07 п.3, D-63): сказать первой строкой — код; «просел» — к прошлому периоду
            messages.append({"role": "system", "content": PLAN_BY_MANAGER_HINT})
        if (
            ctx
            and ctx.get("by")
            and not ctx.get("compare")
            and ctx.get("month_from")
            and _PERIOD_WORDS.search(question)
        ):
            # уточнение меняет только период (П-7, D-58): оба периода и изменение, а не только новый
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "Это уточнение меняет только период. Покажи оба периода и изменение: compare_revenue "
                        f"по {ctx['by'][0]} — период контекста {ctx['month_from']}..{ctx['month_to']} и новый период "
                        "(раньше — A, позже — B), тот же срез."
                    ),
                }
            )
        rel = relative_period(question, today_iso(), cov_from, cov_to)
        assumption = None if rel else month_from_context(question, (ctx or {}).get("month_from"), cov_from, cov_to)
        future = future_plan_month(question, assumption)
        if future:
            # месяц после конца данных, на который есть план: это план и прогноз этого года, а не прошлый год
            assumption = None
            messages.append({"role": "system", "content": FUTURE_PLAN_HINT.format(month=future)})
        if rel:
            messages.append({"role": "system", "content": rel.hint()})
        if assumption:
            messages.append({"role": "system", "content": assumption.hint()})
        season = None if assumption or (ctx or {}).get("compare") else season_hint(question, cov_from, cov_to)
        if season:
            messages.append({"role": "system", "content": season})
        if standing_question(question):
            messages.append({"role": "system", "content": STANDING_HINT})
        mine = MINE_WORDS.search(question)
        city = getattr(self, "_city", None)
        if mine and city:
            messages.append({"role": "system", "content": MINE_HINT.format(city=city)})
        self._scope = city_scope(question, city, known_word_forms([*index.regions, *dicts.regions]))
        if self._scope and not mine:
            messages.append({"role": "system", "content": CITY_HINT.format(city=self._scope)})
        payloads: list[dict[str, Any]] = []
        passports: list[dict[str, Any]] = []
        self._trace: list[str] = []
        retried = False
        called = False  # был ли за вопрос хоть один вызов инструмента (I-13)
        forced = False  # повтор с обязательным вызовом уже был
        steps = 0
        model = ""
        result: AskResult | None = None
        last_text = ""

        try:
            while steps < self.max_steps:
                if self.clock() - started > self.deadline_s:
                    break
                steps += 1
                need_tool = forced and not called
                resp: ChatResponse = self.llm.chat(qid, messages, TOOLS, step=f"step{steps}", require_tool=need_tool)
                model = resp.model or model
                if resp.tool_calls:
                    called = True
                    messages.append({"role": "assistant", "content": resp.content, "tool_calls": resp.tool_calls})
                    for call in resp.tool_calls:
                        content = self._call_tool(call, payloads, passports)
                        messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": content})
                    continue
                last_text = (resp.content or "").strip()
                if not called and not no_call_needed(last_text):
                    # ответ о данных без единого расчёта не может быть ok (I-13): один повтор с обязательным
                    # вызовом инструмента; не помог — отказ «не посчитал — переспросите»
                    if not forced:
                        forced = True
                        self._trace.append("Повтор ответа: ответ без расчёта по данным")
                        messages.append({"role": "assistant", "content": last_text})
                        messages.append({"role": "user", "content": RETRY_NO_CALL})
                        continue
                    result = AskResult(qid, "no_answer", NO_CALL_TEXT, passports)
                    last_text = ""
                    break
                bad, prompts, issues = answer_issues(last_text, payloads, question, assumption, rel)
                if prompts and not retried:
                    retried = True
                    # причина повтора — в шагах ответа (видно человеку и в замерах времени, 07 п.5)
                    self._trace.append("Повтор ответа: " + "; ".join(p.split(".")[0][:90] for p in prompts))
                    messages.append({"role": "assistant", "content": last_text})
                    messages.append({"role": "user", "content": " ".join(prompts) + " Дай ответ заново."})
                    continue
                if CHECKER_TALK.search(last_text):
                    # повтор не помог — вырезаем обращения к проверке; это подача, а не ошибка в числах
                    last_text = cut_checker_talk(last_text)
                    issues = [i for i in issues if not i.startswith("ответ обращается к проверке")]
                status = "unverified" if bad or issues else "ok"
                answer = mark_unverified(last_text, bad) if bad else last_text
                tail = tail_line(last_text, payloads)
                if tail:
                    answer = answer.rstrip() + "\n\n" + tail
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

        if result is None and not any(p.get("outcome") == "ok" for p in passports):
            # ни одного расчёта до лимита — подходящего инструмента нет: честный отказ, а не «не досчитано»
            result = AskResult(qid, "no_answer", NO_TOOL_TEXT, passports)
            last_text = ""
        if result is None:
            note = "Не досчитано: упёрлись в лимит шагов или времени (D-23)."
            if passports:
                note += " Подтверждённые числа — в паспортах ниже."
            if last_text:
                sources = collect_sources([*payloads, question])
                note = mark_unverified(last_text, unverified_numbers(last_text, sources)) + "\n\n" + note
            result = AskResult(qid, "no_answer", note, passports)

        primary = _primary(passports, assumption, rel)
        if result.status in ("ok", "unverified"):
            result.understood = understood_from(primary) if primary else None
            line = understood_text(result.understood) if result.understood else None
            result.answer = with_understood_line(result.answer, line)
        said = rel or assumption
        absent = said.absent_line(data_last_date()) if said else None
        if plan_by_manager and result.status in ("ok", "unverified"):
            # строку пишет код — та же мысль от модели не повторяется (08, п.4, D-65)
            result.answer = PLAN_BY_MANAGER_LINE + "\n" + cut_sentences(result.answer, PLAN_MGR_SAID)
        fmt = next(
            (c for p in payloads for c in p.get("caveats", []) if str(c).startswith(DISCOUNT_FORMAT_PREFIX)), None
        )
        if fmt and result.status in ("ok", "unverified"):
            # известный сбой поля — первым (задание 13, п.2): строку пишет код, та же мысль модели вырезается
            short = fmt.split(" — ")[0].replace(f"{DISCOUNT_FORMAT_PREFIX}: ", "")
            line = f"Сначала о данных: {short} — это смена формата записи, а не бизнес; значения приведены."
            result.answer = line + "\n" + cut_sentences(result.answer, FORMAT_SAID)
        if result.status in ("ok", "unverified"):
            result.answer = season_with_number(result.answer, payloads)
        plan_alt = next((p["assumption"] for p in payloads if p.get("assumption")), None)
        if plan_alt and result.status in ("ok", "unverified"):
            # плана за период вопроса нет — взят ближайший год с планом; допущение пишет код (П-8, D-58)
            result.answer = plan_alt + "\n" + result.answer
        if absent and result.status in ("ok", "unverified") and passports:
            # месяца нет в последнем году выгрузки — допущение о годе пишет код, первой строкой (O-11, D-47)
            result.answer = absent + "\n" + result.answer
        if res.assumptions:
            result.answer = "\n".join(res.assumptions) + "\n" + result.answer
        if mine and not city and result.status in ("ok", "unverified"):
            result.answer = MINE_NO_CITY + "\n" + result.answer
        regions = ((result.understood or {}).get("filters") or {}).get("region") or []
        city = regions[0] if len(regions) == 1 else None
        result.answer = GENDER_MARK.sub("", self.llm.guard.pseudonymizer.reveal(result.answer, city))
        result.trace = [self.llm.guard.pseudonymizer.reveal(t, city) for t in self._trace]
        result.steps = steps
        result.seconds = round(self.clock() - started, 2)
        result.cost_rub = round(self.llm.ledger.spent_question(qid), 4)
        result.model = model or served_model(self.llm.provider_cfg)
        return result

    def _scoped(self, name: str, fn: dict[str, Any]) -> dict[str, Any]:
        """Город пользователя — в фильтр любого инструмента, где модель не задала регион (задание 15, п.1)."""
        scope = getattr(self, "_scope", None)
        if not scope or name not in REGION_TOOLS:
            return fn
        args = tool_args(fn.get("arguments"))
        flt = args.get("filters") or {}
        by = args.get("by")
        by_region = by == "region" or (isinstance(by, list) and "region" in by)
        if not isinstance(flt, dict) or flt.get("region") or by_region:
            return fn
        return {**fn, "arguments": {**args, "filters": {**flt, "region": [scope]}}}

    def _call_tool(
        self, call: dict[str, Any], payloads: list[dict[str, Any]], passports: list[dict[str, Any]]
    ) -> dict[str, Any]:
        fn = call.get("function") or {}
        name = fn.get("name")
        if name not in TOOL_NAMES:
            return {"error": f"нет инструмента {name!r}; есть {', '.join(sorted(TOOL_NAMES))}"}
        try:
            fn = self._scoped(name, fn)
            if name == TONNAGE_TOOL:
                tr = run_tonnage(fn.get("arguments"))
                payload = {"tool": TONNAGE_TOOL, **tr.payload()}
                hp = (
                    {**tr.passport, "outcome": tr.outcome}
                    if tr.passport
                    else {
                        "metric": "tonnage",
                        "outcome": tr.outcome,
                        "filters": tr.filters,
                        "by": [],
                        "period": tr.period,
                        "caveats": tr.caveats,
                    }
                )
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == RETURNS_TOOL:
                rr = run_returns(fn.get("arguments"))
                payload = {"tool": RETURNS_TOOL, **rr.payload()}
                hp = (
                    {**rr.passport, "outcome": rr.outcome}
                    if rr.passport
                    else {
                        "metric": "returns",
                        "outcome": rr.outcome,
                        "filters": rr.filters,
                        "by": [],
                        "period": rr.period,
                        "caveats": rr.caveats,
                    }
                )
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == DISCOUNT_TOOL:
                args = tool_args(fn.get("arguments"))
                unknown = set(args) - {"filters", "by", "month_from", "month_to", "date_from", "date_to"}
                if unknown:
                    raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
                ds = discount_stats(
                    filters=args.get("filters") or None,
                    by=args.get("by") or None,
                    month_from=args.get("month_from") or None,
                    month_to=args.get("month_to") or None,
                    date_from=args.get("date_from") or None,
                    date_to=args.get("date_to") or None,
                )
                payload = {"tool": DISCOUNT_TOOL, **ds.payload()}
                hp = {**ds.passport, "outcome": ds.outcome}
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == COMPLETENESS_TOOL:
                args = tool_args(fn.get("arguments"))
                unknown = set(args) - {"filters", "date_from", "date_to"}
                if unknown:
                    raise QueryError(f"неизвестные аргументы: {', '.join(sorted(unknown))}")
                cm = completeness(
                    filters=args.get("filters") or None,
                    date_from=args.get("date_from") or None,
                    date_to=args.get("date_to") or None,
                )
                payload = {"tool": COMPLETENESS_TOOL, **cm.payload()}
                hp = (
                    {**cm.passport, "outcome": cm.outcome}
                    if cm.passport
                    else {
                        "metric": "completeness",
                        "outcome": cm.outcome,
                        "filters": cm.filters,
                        "by": [],
                        "period": cm.period,
                        "caveats": cm.caveats,
                    }
                )
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == MANAGERS_TOOL:
                mr = run_managers(fn.get("arguments"))
                payload = {"tool": MANAGERS_TOOL, **mr.payload()}
                hp = (
                    {**mr.passport, "outcome": mr.outcome}
                    if mr.passport
                    else {
                        "metric": "managers",
                        "outcome": mr.outcome,
                        "filters": mr.filters,
                        "by": [],
                        "period": {},
                        "caveats": mr.caveats,
                    }
                )
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == CLIENTS_TOOL:
                cr = run_clients(fn.get("arguments"))
                payload = {"tool": CLIENTS_TOOL, **cr.payload()}
                hp = (
                    {**cr.passport, "outcome": cr.outcome}
                    if cr.passport
                    else {
                        "metric": "clients",
                        "outcome": cr.outcome,
                        "filters": cr.filters,
                        "by": [],
                        "period": {},
                        "caveats": cr.caveats,
                    }
                )
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == PLAN_TOOL:
                pf = run_plan_fact(fn.get("arguments"))
                payload = {"tool": PLAN_TOOL, **pf.payload()}
                hp = {**pf.passport, "outcome": pf.outcome} if pf.passport else plan_passport_empty(pf)
                passports.append(hp)
                self._trace.append(trace_line(hp))
            elif name == COMPARE_TOOL:
                cmp = run_compare(fn.get("arguments"))
                payload = compare_payload(cmp)
                passports.extend([human_passport(cmp.a), human_passport(cmp.b), cmp.passport])
                self._trace.append(trace_line(cmp.passport))
            else:
                result = run_tool(fn.get("arguments"))
                payload = tool_payload(result)
                passports.append(human_passport(result))
                self._trace.append(trace_line(passports[-1]))
        except (QueryError, ValueError, TypeError) as exc:
            self._trace.append(f"Запрос не выполнен: {exc}")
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


_INDEX: dict[tuple[str, float], Index] = {}


_MANAGERS: dict[tuple[str, float], list[ManagerRef]] = {}


def manager_index() -> list[ManagerRef]:
    """Справочник менеджеров для поиска по фамилии; пересобирается вместе с clean.db."""
    db = clean_db_path()
    try:
        key = (str(db), db.stat().st_mtime)
    except OSError:
        return []
    if key not in _MANAGERS:
        _MANAGERS.clear()
        _MANAGERS[key] = load_managers(db)
    return _MANAGERS[key]


def entity_index() -> Index:
    """Справочник названий из clean.db; пересобирается, если clean.db пересобрана."""
    db = clean_db_path()
    try:
        key = (str(db), db.stat().st_mtime)
    except OSError:
        return Index([], {}, {})
    if key not in _INDEX:
        _INDEX.clear()
        _INDEX[key] = Index.load(db, load_dictionaries())
    return _INDEX[key]


def build_agent(provider_name: str | None = None) -> Agent:
    """Агент из конфига. Провайдер: аргумент → KP_PROVIDER → default_provider. mock — ответ без сети."""
    provider_name = provider_name or os.environ.get("KP_PROVIDER") or None
    config = load_config()
    mock = MockProvider(demo_mock_reply) if config.provider(provider_name).kind == "mock" else None
    return Agent(LLM(config, provider_name=provider_name, provider=mock))
