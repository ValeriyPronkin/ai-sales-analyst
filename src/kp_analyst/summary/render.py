"""Три главных пункта и текст сводки (I-16). Выбор и все числа — код; модель только переписывает пункт словами.

Пункт: что случилось → насколько (₽, %) → почему (только из данных; иначе «гипотеза: …, проверить: …») → что
сделать и кому. Порядок — по деньгам в месяц; риск невыполнения плана, пока месяц не кончился, — срочнее.
Проблемы данных в пункты не попадают (бизнес-выводов из сбоев нет): регионы, задетые сбоем выгрузки, — без пункта.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from kp_analyst.summary.facts import Facts

MONTHS_GEN = [
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
MONTHS_PREP = [
    "",
    "январе",
    "феврале",
    "марте",
    "апреле",
    "мае",
    "июне",
    "июле",
    "августе",
    "сентябре",
    "октябре",
    "ноябре",
    "декабре",
]
MONTHS_NOM = [
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
]


def plural(n: int, one: str, few: str, many: str) -> str:
    """1 клиент, 3 клиента, 81 клиент, 15 клиентов."""
    n10, n100 = n % 10, n % 100
    word = one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many
    return f"{n} {word}"


def rub(v: float) -> str:
    """1 234 567 → «1,23 млн ₽»; 234 567 → «235 тыс. ₽»; меньше — целыми рублями."""
    a = abs(v)
    if a >= 1_000_000:
        return f"{v / 1_000_000:.2f}".replace(".", ",") + " млн ₽"
    if a >= 1_000:
        return f"{v / 1_000:.0f} тыс. ₽"
    return f"{v:.0f} ₽"


def pct(v: float | None, sign: bool = True) -> str:
    if v is None:
        return "—"
    return (f"{v:+.1f}" if sign else f"{v:.1f}").replace(".", ",") + " %"


def day(iso: str, year: bool = False) -> str:
    d = dt.date.fromisoformat(iso)
    return d.strftime("%d.%m.%Y" if year else "%d.%m")


def fired_text(f: Facts, x: dict[str, Any]) -> str:
    """«manager#M14 уволена 29.05.2026, за ней в CRM ещё 14 покупающих клиентов» — род из справочника (D-63)."""
    g = (f.managers_info.get(x["manager"]) or {}).get("gender")
    fem = g == "женский"
    who = "ней" if fem else "ним" if g == "мужской" else "этим менеджером"
    return (
        f"{x['manager']} {'уволена' if fem else 'уволен' if g else 'уволен(а)'} {day(x['fire_date'], True)}, "
        f"за {who} в CRM ещё "
        f"{plural(x['clients'], 'покупающий клиент', 'покупающих клиента', 'покупающих клиентов')} "
        f"({rub(x['month_rub'])} в месяц)"
    )


def reason_text(info: dict[str, Any] | None, code: str | None = None) -> str:
    """«R07 «возврат по договорённости» — новый код, впервые 05.10.2026» (расшифровка — из выгрузки, если она есть)."""
    info = info or {}
    code = info.get("code") or code or "?"
    out = code + (f" «{info['label']}»" if info.get("label") else "")
    if info.get("new") and info.get("first_date"):
        out += f" — новый код, впервые {day(info['first_date'], True)}"
    return out


def known_cause_action(info: dict[str, Any] | None) -> str | None:
    """Причина в данных уже есть — действие из неё, а не «выяснить причину» (задание 10, п.2)."""
    if not info or not info.get("label"):
        return None
    return (
        f"проверить по накладным, кто и на каких условиях согласовал «{info['label']}» ({info['code']}), и "
        "пересчитать выполнение плана периода отгрузки"
    )


# --- три главных пункта ---------------------------------------------------------------------------------------


def candidates(f: Facts) -> list[dict[str, Any]]:
    """Кандидаты в главные пункты: деньги в месяц, срочность, «почему» из данных, кому и что сделать."""
    out: list[dict[str, Any]] = []
    plan = f.plan
    affected = set(f.affected_regions)
    month = int(plan["month"][5:7])
    fired_by_region = {x["region"]: x for x in f.clients["fired"]}
    for r in plan["rows"]:
        if r.get("prior_check") and r["region"] not in affected:
            out.append(_prior_item(f, r))
            continue  # тот же филиал — одна история: план периода отгрузки и этот месяц за вычетом возвратов
        late = r["on_track"] is False if not plan["closed"] else (r["pct_net"] or 0) < 100
        if r["region"] in affected or not late or not r["plan"]:
            continue
        gap = float(r["plan"]) - float(r["forecast"])
        ex = r.get("explain") or {}
        why = []
        if ex and ex["diff"] < 0 and ex["gone"] < 0:
            why.append(
                f"к тому же периоду прошлого года {rub(ex['diff'])}: "
                f"{plural(ex['gone_clients'], 'клиент', 'клиента', 'клиентов')} прошлого года "
                f"в этом месяце не покупали ({rub(ex['gone'])}), новые дали {rub(ex['new'])}"
            )
        fired = fired_by_region.get(r["region"])
        if fired:
            why.append(fired_text(f, fired))
        done = "не выполнен" if plan["closed"] else "не успевает"
        out.append(
            {
                "kind": "plan_risk",
                "key": f"plan:{r['region']}",
                "numbers": {"gap": round(gap, 2)},
                "entities": {f"region:{r['region']}"} | ({fired["manager"]} if fired else set()),
                "money": gap,
                "urgent": not plan["closed"],
                "what": f"{r['region']} — план {MONTHS_GEN[month]} {done}",
                "how_much": (
                    f"{pct(r['pct_net'], False)} плана к {day(plan['date_to'])} за вычетом возвратов"
                    + (f" (по отгрузкам {pct(r['pct'], False)})" if r["returns_big"] else "")
                    + ("" if plan["closed"] else f", прогноз {pct(r['forecast_pct'], False)}")
                    + f", не хватает {rub(gap)}"
                ),
                "why": "; ".join(why) or None,
                "hypothesis": None
                if why
                else "спрос или ассортимент филиала; проверить: выручку по клиентам к прошлому году",
                "who": f"руководителю филиала {r['region']}",
                "do": (f"передать клиентов менеджера {fired['manager']} действующим менеджерам; " if fired else "")
                + "по списку ушедших с прошлого года клиентов — обзвон крупных",
            }
        )
    ret = f.returns
    # всплеск, который уже объяснён пунктом «под вопросом план периода отгрузки», — не второй пункт (задание 10)
    prior_codes = {
        ((r.get("prior_check") or {}).get("detail") or {}).get("reason", {}).get("code") for r in plan["rows"]
    }
    if ret["spike"] and ret.get("by_reason") and ret["by_reason"][0]["reason"] not in prior_codes:
        top = ret["by_reason"][0]
        sh = ret.get("shipments") or {}
        cl = (ret.get("by_client") or [{}])[0]
        excess = float(ret["amount"]) - float(ret["revenue"]) * float(ret["norm_pct"] or 0) / 100
        out.append(
            {
                "kind": "returns_spike",
                "key": f"returns:{top['reason']}",
                "entities": {str(cl.get("client")), str(cl.get("manager"))},
                "money": excess * 30 / f.period.days,
                "urgent": True,
                "what": f"всплеск возвратов по причине {top['reason']}",
                "how_much": (
                    f"{rub(ret['amount'])}, {pct(ret['pct'], False)} выручки недели при обычных "
                    f"{pct(ret['norm_pct'], False)}; на {top['reason']} — {pct(top['share_pct'], False)}"
                ),
                "why": (
                    f"код {reason_text(top.get('info'), top['reason'])}; возвращают отгрузки "
                    f"{day(sh['order_from'])}–{day(sh['order_to'], True)}; больше всего — "
                    f"{cl.get('client')} ({cl.get('region')}, {rub(cl.get('amount') or 0)})"
                )
                if sh.get("order_from") and cl.get("client")
                else None,
                "hypothesis": "ошибочная или некачественная партия; проверить: товары и накладные этих отгрузок",
                "who": f"финансовому контролёру и менеджеру {cl.get('manager')}"
                if cl.get("manager")
                else "финансовому контролёру",
                "do": known_cause_action(top.get("info"))
                or f"сверить отгрузки и причину {top['reason']} с клиентом, решить по партии",
            }
        )
    # резко упавшие клиенты — по менеджеру: одна история, а не три пункта
    groups: dict[str, list[dict[str, Any]]] = {}
    for x in f.clients.get("dropped_all", f.clients["dropped"]):
        if x.get("region") not in affected:
            groups.setdefault(str(x.get("manager")), []).append(x)
    for mgr, xs in groups.items():
        before = sum(float(x["before"]) for x in xs)
        after = sum(float(x["after"]) for x in xs)
        returned = sum(float(x.get("returned") or 0) for x in xs)
        reasons = sorted({str(x.get("returned_reason")) for x in xs if x.get("returned_reason")})
        info = next((x.get("returned_info") for x in xs if x.get("returned_info")), None)
        by_returns = returned >= 0.5 * (sum(float(x["before"]) for x in xs) - sum(float(x["after"]) for x in xs))
        who = ", ".join(x["client"] for x in xs)
        n = len(xs)
        out.append(
            {
                "kind": "client_drop",
                "key": f"drop:{mgr}",
                "numbers": {"before": round(before, 2), "after": round(after, 2), "returned": round(returned, 2)},
                "entities": {mgr, *(x["client"] for x in xs)},
                "money": (before - after) * 30 / 28,
                "urgent": False,
                "what": (
                    f"{n} крупных клиента" if 1 < n < 5 else f"{n} крупных клиентов" if n > 1 else "крупный клиент"
                )
                + f" менеджера {mgr} ({xs[0].get('region')}) резко сократили закупки".replace(
                    "сократили", "сократил" if n == 1 else "сократили"
                ),
                "how_much": f"{rub(after)} за 28 дней против {rub(before)} до этого ({who})",
                "why": (
                    f"до этого были крупные отгрузки, затем возвраты {rub(returned)} по причине "
                    + (reason_text(info) if info and len(reasons) == 1 else ", ".join(reasons))
                )
                if by_returns
                else None,
                "hypothesis": "перенос закупок к другому поставщику или разовый крупный заказ раньше; "
                "проверить: заказы клиентов за 2 месяца",
                "who": f"финансовому контролёру и менеджеру {mgr}" if by_returns else f"менеджеру {mgr}",
                "do": (known_cause_action(info) if by_returns else None)
                or (
                    "выяснить у клиентов причину"
                    + (", вместе с финансовым контролёром — что с возвращённой партией" if by_returns else "")
                ),
            }
        )
    for x in f.clients["lost"]:
        if x.get("region") in affected:
            continue
        out.append(
            {
                "kind": "client_lost",
                "key": f"lost:{x['client']}",
                "entities": {x["client"], str(x.get("manager"))},
                "money": float(x["month_rub"]),
                "urgent": False,
                "what": f"{x['client']} ({x.get('region')}) перестал покупать",
                "how_much": f"{f.clients['window_months']} мес. без покупок, раньше — {rub(x['month_rub'])} в месяц",
                "why": None,
                "hypothesis": "ушёл к конкуренту или закрылся; проверить: звонок клиенту",
                "who": f"менеджеру {x.get('manager')}",
                "do": "позвонить клиенту на этой неделе",
            }
        )
    for m in f.managers["rows"]:
        if m["region"] in affected:
            continue
        out.append(
            {
                "kind": "manager_drop",
                "key": f"mgr:{m['manager']}",
                "entities": {m["manager"]},
                "money": (float(m["avg28"]) - float(m["last28"])) * 30 / 28,
                "urgent": False,
                "what": f"у {m['manager']} ({m['region']}) продажи упали к своим прошлым месяцам",
                "how_much": f"{rub(m['last28'])} за 28 дней против обычных {rub(m['avg28'])} ({pct(m['pct'])})",
                "why": None
                if m["in_directory"]
                else "кода нет в справочнике менеджеров — кто это, по выгрузке не сказать",
                "hypothesis": "отпуск, уход крупного клиента или перераспределение; проверить: клиентов менеджера",
                "who": f"руководителю филиала {m['region']}",
                "do": "разобрать с менеджером его клиентов" if m["in_directory"] else "выяснить, чей это код, у ИТ",
            }
        )
    return out


def _prior_item(f: Facts, r: dict[str, Any]) -> dict[str, Any]:
    """Возвраты этого месяца к отгрузкам прошлого периода: под вопросом выполнение плана того периода (задание 10)."""
    pc = r["prior_check"]
    d = pc.get("detail") or {}
    month_now = MONTHS_NOM[int(f.plan["month"][5:7])]
    pm = pc["month_from"]
    prior_name = MONTHS_GEN[int(pm[5:7])] if pc["month_from"] == pc["month_to"] else f"{pm}–{pc['month_to']}"
    top = (d.get("clients") or [{}])[0]
    info = d.get("reason") or {}
    ship = f"отгрузок {day(d['ship_from'])}–{day(d['ship_to'], True)}" if d.get("ship_from") else "прошлых отгрузок"
    return {
        "kind": "plan_returns",
        "key": f"prior:{r['region']}",
        "numbers": {"returns_prior": r["returns_prior"]},
        "entities": {
            f"region:{r['region']}",
            *(str(c.get("client")) for c in d.get("clients", [])),
            *(str(c.get("manager")) for c in d.get("clients", [])),
        },
        "money": float(r["returns_prior"]),
        "urgent": True,
        "what": f"{r['region']} — под вопросом выполнение плана {prior_name}",
        "how_much": (
            f"в {MONTHS_PREP[int(f.plan['month'][5:7])]} вернули {rub(r['returns_prior'])} {ship}: план {prior_name} — "
            f"{pct(pc['pct'], False)} по отгрузкам, без вернувшихся — {pct(pc['pct_net_shipments'], False)}; "
            f"{month_now} — {pct(r['pct'], False)} по отгрузкам, за вычетом возвратов — {pct(r['pct_net'], False)}"
        ),
        "why": f"возвраты по коду {reason_text(info)}"
        + (f"; больше всего — {top.get('client')} ({rub(top.get('amount') or 0)})" if top.get("client") else ""),
        "hypothesis": None,
        "who": f"финансовому контролёру и руководителю филиала {r['region']}",
        "do": known_cause_action(info)
        or f"разобрать эти возвраты по накладным и пересчитать выполнение плана {prior_name}",
    }


def select_top(f: Facts, n: int = 3, urgent_factor: float = 1.5) -> list[dict[str, Any]]:
    """Детерминированно: деньги в месяц × срочность; клиент или менеджер не повторяется в двух пунктах."""
    cands = candidates(f)
    for c in cands:
        c["score"] = round(c["money"] * (urgent_factor if c["urgent"] else 1.0), 2)
    cands.sort(key=lambda c: (-c["score"], c["key"]))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in cands:
        ents = {e for e in c["entities"] if e and e != "None" and ("#" in e or e.startswith("region:"))}
        if c["money"] <= 0 or ents & seen:
            continue
        out.append(c)
        seen |= ents
        if len(out) == n:
            break
    return out


def item_text(c: dict[str, Any]) -> str:
    """Пункт шаблоном: что → насколько → почему / гипотеза → кому и что сделать."""
    what = c["what"] if "#" in c["what"][:12] else c["what"][0].upper() + c["what"][1:]
    parts = [f"**{what}**: {c['how_much']}."]
    if c.get("why"):
        parts.append(f"Почему: {c['why']}.")
    else:
        parts.append(f"Гипотеза: {c['hypothesis']}.")
    parts.append(f"Кому: {c['who']} — {c['do']}.")
    return " ".join(parts)


# --- текст сводки ---------------------------------------------------------------------------------------------


def render(f: Facts, items: list[str]) -> str:
    p = f.period
    lines: list[str] = []
    month_word = MONTHS_NOM[int(p.end[5:7])]
    a, b = dt.date.fromisoformat(p.week_from), dt.date.fromisoformat(p.week_to)
    span = f"{a:%d}–{b:%d.%m.%Y}" if a.month == b.month else f"{a:%d.%m}–{b:%d.%m.%Y}"
    head = f"**Неделя {span} и {month_word} к {day(p.end)}; данные по {day(p.last_day, True)}**"
    if p.incomplete:
        head += f" · неделя неполная: {p.days} дн. из 7, сравнения — по тем же {p.days} дням"
    lines.append(head)
    for w in f.warning:
        if w["kind"] == "open":
            lines.append(
                f"⚠ Период не закрыт: с {day(w['date_from'])} {pct(w['share_tail_pct'], False)} строк — в статусе, "
                f"который обычно у {pct(w['share_usual_pct'], False)} (похоже, заказы ещё не отгружены, "
                f"{rub(w['amount'])}): последний месяц сравнивать с прошлыми рано."
            )
            continue
        what = "не загружен" if w["kind"] == "gap" else "загружен не до конца"
        lines.append(
            f"⚠ Склад {w['warehouse']} {what}: {day(w['date_from'])}–{day(w['date_to'], True)} — его цифры занижены"
            + (f" ({', '.join(f.affected_regions)})" if f.affected_regions else "")
            + "."
        )
    plan = f.plan
    lines.append("")
    lines.append(f"**План {MONTHS_GEN[int(plan['month'][5:7])]} к {day(plan['date_to'])}**")
    lines.append(
        "| Филиал | Отгружено | Возвраты | План месяца | Выполнение за вычетом возвратов | Итог | К прошлому году |"
    )
    lines.append("|---|---|---|---|---|---|---|")
    for r in plan["rows"]:
        if plan["closed"]:
            fc = "выполнен" if r["met"] else "не выполнен"
            if r["met_shipped"] and not r["met"]:
                fc += f": по отгрузкам {pct(r['pct'], False)}, но возвраты {rub(r['returns'])}"
            elif r["met"] and r["returns_big"]:
                fc += f", но возвраты — {pct(r['returns_pct_of_fact'], False)} отгрузок"
        else:
            fc = ("успеваем" if r["on_track"] else "не успеваем") + f" ({pct(r['forecast_pct'], False)})"
            if r["returns_big"]:
                fc += f"; возвраты — {pct(r['returns_pct_of_fact'], False)} отгрузок"
        if r.get("prior_check"):
            fc += f"; под вопросом план {MONTHS_GEN[int(r['prior_check']['month_from'][5:7])]}"
        note = " · план занижен? вопрос к финансам" if r["suspicious"] else ""
        lines.append(
            f"| {r['region']} | {rub(r['fact'])} | {rub(r['returns'])} | {rub(r['plan'])} | "
            f"{pct(r['pct_net'], False)} | {fc}{note} | {pct(r['ya_pct'])} |"
        )
    lines.append(
        f"| **Всего** | {rub(plan['fact'])} | {rub(plan['returns'])} | {rub(plan['plan'])} | "
        f"{pct(plan['pct_net'], False)} | | |"
    )
    lines.append("")
    lines.append("**Главное**")
    for i, t in enumerate(items, 1):
        lines.append(f"{i}. {t}")
    ch = f.changes
    t = ch["total"]
    lines.append("")
    lines.append(
        f"**Неделя:** выручка {rub(t['cur'])} — {pct(t['prev_pct'])} к прошлой неделе, {pct(t['ya_pct'])} к той же "
        "неделе год назад."
    )
    dims = {"region": "", "category": "категория ", "channel": "канал "}
    for r in ch["rows"]:
        line = (
            f"- {dims[r['dim']]}{r['group']}: {rub(r['cur'])}, {pct(r['prev_pct'])} к прошлой неделе "
            f"({rub(r['prev_diff'])}), {pct(r['ya_pct'])} к году"
        )
        chk = r.get("check")
        if chk:
            whs = ", ".join(chk["warehouses"])
            if chk["load_ok"]:
                line += f" — выгрузка в порядке (склад {whs}: все {chk['days']} дн.)"
                m = (chk.get("by_manager") or [None])[0]
                if m and m.get("manager"):
                    line += f"; больше всего упало у {m['manager']} ({rub(m['diff'])})"
            else:
                line += f" — проверить выгрузку склада {whs}: строк меньше обычного и у других филиалов"
        lines.append(line)
    cl = f.clients
    cl_lines = []
    for x in cl["lost"]:
        cl_lines.append(
            f"перестал покупать {x['client']} ({x.get('region')}, {x.get('manager')}): "
            f"{rub(x['month_rub'])} в месяц, последняя покупка {day(x['last_date'], True)}"
        )
    for x in cl["new"]:
        cl_lines.append(
            f"новый {x['client']} ({x.get('region')}, {x.get('manager')}): {rub(x['rub'])} с {day(x['first_date'])}"
        )
    for x in cl["dropped"]:
        cl_lines.append(
            f"резко упал {x['client']} ({x.get('region')}, {x.get('manager')}): {rub(x['after'])} за 28 дней "
            f"против {rub(x['before'])}"
        )
    for x in cl["fired"]:
        cl_lines.append(f"{x['region']}: {fired_text(f, x)} — не переданы")
    if cl_lines:
        lines.append("")
        lines.append("**Клиенты**")
        lines += [f"- {x}" for x in cl_lines]
    if f.managers["rows"]:
        lines.append("")
        lines.append("**Менеджеры** (к своим прошлым месяцам — плана по менеджерам в данных нет)")
        for m in f.managers["rows"]:
            lines.append(
                f"- {m['manager']} ({m['region']}): {rub(m['last28'])} за 28 дней против обычных {rub(m['avg28'])} "
                f"({pct(m['pct'])})"
            )
    r = f.returns
    lines.append("")
    if not r["spike"]:
        lines.append(f"**Возвраты:** в норме ({pct(r['pct'], False)} к выручке; обычно {pct(r['norm_pct'], False)}).")
    else:
        lines.append(
            f"**Возвраты:** {rub(r['amount'])} — {pct(r['pct'], False)} к выручке при обычных "
            f"{pct(r['norm_pct'], False)}."
        )
        reasons = ", ".join(
            f"{reason_text(x.get('info'), x['reason']) if i == 0 else x['reason']} {rub(x['amount'])}"
            for i, x in enumerate(r["by_reason"][:2])
        )
        clients = ", ".join(f"{x['client']} {rub(x['amount'])}" for x in r.get("by_client", [])[:2])
        lines.append(f"- по причине: {reasons}; по клиенту: {clients}")
        sh = r.get("shipments") or {}
        if sh.get("order_from"):
            lines.append(
                f"- {sh['reason']} относится к отгрузкам {day(sh['order_from'])}–{day(sh['order_to'], True)} "
                f"({sh['returns']} возвратов)"
            )
    d = f.data
    lines.append("")
    lines.append("**Проблемы данных**")
    new_fixed = [x for x in d["auto_fixed"] if not x["recurring"]]
    new_it = [x for x in d["to_it"] if not x["recurring"]]
    for x in new_fixed:
        lines.append(f"- исправлено автоматически: {x['text']}, склад {x['warehouse']} — {x['rows']} строк")
    by_text: dict[str, list[dict[str, Any]]] = {}
    for x in new_it:
        by_text.setdefault(x["text"], []).append(x)
    for text, xs in by_text.items():
        vals = sorted({v for x in xs for v in x.get("values", [])})
        text = text + (f" ({', '.join(vals)})" if vals else "")
        whs = ", ".join(sorted(str(x["warehouse"]) for x in xs))
        lines.append(f"- сообщить ИТ: {text} (склад {whs}) — {sum(x['rows'] for x in xs)} строк")
    old = sorted(
        {
            x["text"] + (f" ({', '.join(x['values'])})" if x.get("values") else "")
            for x in d["auto_fixed"] + d["to_it"]
            if x["recurring"]
        }
    )
    if old:
        lines.append(f"- без изменений с прошлых месяцев: {'; '.join(old)} — подробно в отчёте качества данных")
    if not (new_fixed or new_it or old or f.warning):
        lines.append("- новых нет")
    return "\n".join(lines)
