"""Сводка недели целиком (I-16): факты → три главных пункта → текст → имена для человека → кэш.

Модель только переписывает каждый из трёх пунктов словами — по готовому тексту из фактов. Её текст принимается,
если все его числа есть в исходном пункте (та же проверка, что у ответов, D-8) и все клиенты и менеджеры на месте;
иначе остаётся пункт, собранный кодом. Остальные блоки пишет код.

    uv run --env-file .env python -m kp_analyst.summary [--week ГГГГ-ММ-ДД] [--no-llm] [--refresh]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from kp_analyst.config import REPO_ROOT
from kp_analyst.metrics.query import QueryError, _connect, clean_db_path
from kp_analyst.summary.facts import Facts, collect, load_summary_config
from kp_analyst.summary.render import item_text, render, select_top

CACHE_DIR = REPO_ROOT / "build" / "summary"
PSEUDO = re.compile(r"(?:client|manager)#[\w-]+")
LABELS = ("Почему:", "Гипотеза:", "Кому:")
REWRITE_PROMPT = (
    "Ты пишешь пункт еженедельной сводки для коммерческого директора — он читает её за 2 минуты. Перепиши пункт "
    "ниже живым деловым языком в 2–3 коротких предложения, порядок тот же: что случилось → насколько → почему "
    "(или «гипотеза: …, проверить: …») → кому и что сделать. Заголовок пункта оставь жирным в начале. Числа — только "
    "те, что в пункте, с теми же единицами; ничего не добавляй и не пересчитывай. Обозначения client#… и manager#… "
    "оставь как есть. Метки «Почему:», «Гипотеза:» и «Кому:» сохрани дословно и на своих местах: что после «Почему:» "
    "— факт из данных, что после «Гипотеза:» — непроверенное; причин от себя не добавляй. Без вступлений и без "
    "списков."
)


def _db_key(db: Path) -> str:
    conn = _connect(db)
    try:
        meta = dict(conn.execute("SELECT key, value FROM build_meta").fetchall())
    finally:
        conn.close()
    return hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()[:12]


def rejected(code_text: str, text: str) -> str | None:
    """Почему текст модели нельзя принять вместо пункта кода; None — можно."""
    from kp_analyst.agent.numbers import collect_sources, unverified_numbers

    if not text:
        return "пустой ответ"
    if unverified_numbers(text, collect_sources([code_text])):
        return "числа не из пункта"
    if set(PSEUDO.findall(code_text)) - set(PSEUDO.findall(text)):
        return "пропали клиенты или менеджеры"
    # факт остаётся фактом, гипотеза — гипотезой: метки те же, что в пункте кода (выдуманных причин нет)
    for lb in LABELS:
        if (lb in code_text) != (lb in text) or text.count(lb) > 1:
            return f"метка «{lb}» не на месте"
    if len(text) > len(code_text) * 1.3:
        return "слишком длинно"
    return None


def rewrite(items: list[str], provider: str | None, week: str) -> tuple[list[dict[str, Any]], float, str]:
    """Пункты словами модели — с проверкой чисел и псевдонимов; не прошёл — остаётся текст кода."""
    from kp_analyst.agent.loop import build_agent

    agent = build_agent(provider)
    llm = agent.llm
    if llm.provider_cfg.kind == "mock":
        return [{"text": t, "by_model": False, "note": "mock — текст кода"} for t in items], 0.0, "mock"
    out, cost, model = [], 0.0, ""
    for i, t in enumerate(items):
        qid = f"summary-{week}-{i + 1}-{int(time.time())}"
        try:
            resp = llm.chat(
                qid,
                [{"role": "system", "content": REWRITE_PROMPT}, {"role": "user", "content": t}],
                None,
                max_tokens=400,
                step="summary",
            )
        except Exception as exc:  # сеть, лимит, ключ — остаётся текст кода
            out.append({"text": t, "by_model": False, "note": f"модель недоступна: {type(exc).__name__}"})
            continue
        cost += llm.ledger.spent_question(qid)
        model = resp.model or model
        text = (resp.content or "").strip()
        why = rejected(t, text)
        if why:
            out.append({"text": t, "by_model": False, "note": f"текст модели не принят: {why}"})
        else:
            out.append({"text": text, "by_model": True, "note": ""})
    return out, round(cost, 4), model


_DIM_TEXT = {"region": "филиалам", "category": "категориям", "channel": "каналам"}
_KIND_TEXT = {"cur": "неделя", "prev": "прошлая неделя", "ya": "та же неделя год назад"}


def _ddmm(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}"


def passports(f: Facts) -> list[dict[str, Any]]:
    """«Считал так» сводки: у каждого расчёта — паспорт и тот же вопрос для чата (число сводки = ответ чата)."""
    out: list[dict[str, Any]] = []
    pp = f.plan["passports"]
    out.append(
        {
            "title": "План к дате по филиалам",
            "question": (
                f"Выполнение плана по филиалам на {_ddmm(f.plan['date_to'])}: факт с начала месяца, план, прогноз"
            ),
            "passport": pp["plan"],
        }
    )
    per = pp["plan_ya"].get("period", {})
    out.append(
        {
            "title": "Тот же период год назад",
            "question": f"Выручка по филиалам с {_ddmm(per['date_from'])} по {_ddmm(per['date_to'])}",
            "passport": pp["plan_ya"],
        }
    )
    for key, ps in f.changes["passports"].items():
        _, dim, kind = key.split("_")
        per = ps.get("period", {})
        out.append(
            {
                "title": f"Выручка по {_DIM_TEXT[dim]}: {_KIND_TEXT[kind]}",
                "question": f"Выручка по {_DIM_TEXT[dim]} с {_ddmm(per['date_from'])} по {_ddmm(per['date_to'])}",
                "passport": ps,
            }
        )
    rp = f.returns["passports"]["returns"]
    per = rp.get("period", {})
    out.append(
        {
            "title": "Возвраты недели",
            "question": f"Какая доля возвратов к выручке с {_ddmm(per['date_from'])} по {_ddmm(per['date_to'])}?",
            "passport": rp,
        }
    )
    return out


def _period_text(p: dict[str, Any]) -> str:
    per = p.get("period") or {}
    if per.get("date_from") and per.get("date_to"):
        return f"{_ddmm(per['date_from'])}–{_ddmm(per['date_to'])}"
    if per.get("date_to"):
        return f"{per.get('month_from')} к {_ddmm(per['date_to'])}"
    mf, mt = per.get("month_from"), per.get("month_to")
    return str(mf) if mf == mt else f"{mf}–{mt}"


def passport_digest(f: Facts, items: list[dict[str, Any]]) -> dict[str, Any]:
    """«Считал так» сводки для человека (задание 12, п.5): общий блок один раз — правила выручки, источник, оговорки
    без повторов; дальше — число строкой: что · период · значение · тот же вопрос для чата; формула — только если она
    другая, SQL — свёрнут."""
    from kp_analyst.summary.render import pct, rub

    first = next(x["passport"] for x in items if x["passport"].get("source"))
    base_formula = next(
        (x["passport"]["formula"] for x in items if x["passport"].get("metric") == "revenue"), first.get("formula")
    )
    caveats: list[str] = []
    for x in items:
        for c in x["passport"].get("caveats") or []:
            if c not in caveats:
                caveats.append(c)
    seen = {base_formula}
    numbers: list[dict[str, Any]] = []
    for x in items:
        p = x["passport"]
        metric = p.get("metric")
        if metric == "plan_fact":
            pl = f.plan
            value = (
                f"отгружено {rub(pl['fact'])}, возвраты {rub(pl['returns'])}, за вычетом — {rub(pl['fact_net'])}: "
                f"{pct(pl['pct_net'], False)} плана {rub(pl['plan'])}"
            )
        elif metric == "returns":
            r = f.returns
            value = f"{rub(r['amount'])} — {pct(r['pct'], False)} выручки {rub(r['revenue'])}"
        else:
            value = rub(float(p.get("total") or 0.0))
        formula = p.get("formula")
        same = next((n for n in numbers if n["period"] == _period_text(p) and n["value"] == value), None)
        if same:
            # тот же итог среза в другой разбивке (филиалы / категории / каналы) — одна строка, разбивки перечислены
            dim = x["title"].split(":")[0].removeprefix("Выручка по ").strip()
            same["title"] = same["title"].replace("Выручка по ", "Выручка по ", 1)
            same.setdefault("also", []).append(dim)
            continue
        numbers.append(
            {
                "title": x["title"],
                "period": _period_text(p),
                "value": value,
                "question": x["question"],
                "formula": None if formula in seen else formula,
                "sql": p.get("sql"),
                "params": p.get("params"),
            }
        )
        seen.add(formula)
    for n in numbers:
        also = n.pop("also", None)
        if also:
            head, _, kind = n["title"].partition(":")
            n["title"] = f"{head}, {', '.join(also)}:{kind}"
    src = first.get("source") or {}
    return {
        "common": {
            "formula": base_formula,
            "source": {
                "db": src.get("db"),
                "built_at": src.get("built_at"),
                "exports": src.get("exports", []),
            },
            "caveats": caveats,
        },
        "numbers": numbers,
    }


def build_summary(
    week: str | None = None,
    *,
    provider: str | None = None,
    use_llm: bool = True,
    refresh: bool = False,
    db: Path | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    db = db or clean_db_path()
    cfg = load_summary_config()
    facts = collect(week, db, cfg)
    p = facts.period
    key = f"{p.week_from}-{_db_key(db)}-{'llm-' + (provider or 'default') if use_llm else 'code'}"
    cache = CACHE_DIR / f"{key}.json"
    if cache.exists() and not refresh:
        cached: dict[str, Any] = json.loads(cache.read_text(encoding="utf-8"))
        cached["cached"] = True
        return cached
    top = select_top(facts, int(cfg["top"]["items"]), float(cfg["top"]["urgent_factor"]))
    texts = [item_text(c) for c in top]
    if use_llm:
        items, cost, model = rewrite(texts, provider, p.week_from)
    else:
        items, cost, model = [{"text": t, "by_model": False, "note": "без модели"} for t in texts], 0.0, ""
    md = render(facts, [x["text"] for x in items])
    from kp_analyst.llm.guard import Pseudonymizer

    md = Pseudonymizer.from_clean_db(db).reveal(md)
    result = {
        "week_from": p.week_from,
        "week_to": p.week_to,
        "end": p.end,
        "incomplete": p.incomplete,
        "markdown": md,
        "lines": len(md.splitlines()),
        "top": [
            {
                "key": c["key"],
                "kind": c["kind"],
                "money": round(c["money"], 2),
                "score": c["score"],
                "numbers": c.get("numbers", {}),  # производные суммы пункта — тоже источник для проверки чисел
                **it,
            }
            for c, it in zip(top, items, strict=True)
        ],
        "facts": facts.to_dict(),
        "passports": passport_digest(facts, passports(facts)),
        "passports_full": passports(facts),  # для короткой сводки в чате (D-73)
        "cost_rub": cost,
        "model": model,
        "seconds": round(time.monotonic() - started, 2),
        "cached": False,
    }
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Сводка недели для коммерческого директора")
    ap.add_argument("--week", help="любой день недели, ГГГГ-ММ-ДД; по умолчанию — последняя неделя данных")
    ap.add_argument("--provider", help="провайдер из config/providers.toml")
    ap.add_argument("--no-llm", action="store_true", help="без модели: все пункты — текстом кода")
    ap.add_argument("--refresh", action="store_true", help="пересобрать, не брать из кэша")
    args = ap.parse_args(argv)
    try:
        r = build_summary(args.week, provider=args.provider, use_llm=not args.no_llm, refresh=args.refresh)
    except QueryError as exc:
        print(f"сводка не собрана: {exc}", file=sys.stderr)
        return 2
    print(r["markdown"])
    by_model = sum(1 for x in r["top"] if x["by_model"])
    print(
        f"\n— {r['lines']} строк; пунктов словами модели: {by_model} из {len(r['top'])}; {r['cost_rub']:.2f} ₽, "
        f"{r['seconds']:.1f} с{' (кэш)' if r['cached'] else ''}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
