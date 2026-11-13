"""Раннер eval: прогоняет кейсы `eval/cases.toml` через агента и проверяет ответ по критериям приёмки.

Кейс — один или несколько шагов (цепочка O-08, O-09). Шаг 2+ получает `understood` прошлого ответа как `context`
(D-32), как страница: ответ без расчёта (`understood` пуст) контекст не меняет. Кейс засчитан, если засчитаны
все шаги.

Шаг засчитан, если выполнен хоть один вариант `accept` (все его проверки) и не сработала ни одна `forbid`.
`trap` — известные ошибки: не валят верный ответ, а объясняют, почему шаг не засчитан. `bonus` — «плюс» и
«для полного балла» из `open.md`: в отчёте, на зачёт не влияют.

Проверка (`Check`) — набор условий, все должны выполниться:
- `num` (`rub` | `count` | `pct` | `any`) с `min`/`max` — в ответе есть такое число в диапазоне (включительно);
- `re` — регулярное выражение (или список — все), без учёта регистра;
- `near` — список регулярок: есть фрагмент ответа (строка или фраза), где есть все они (и число `num`, если задано);
- `order` — регулярки встречаются все и в этом порядке: позиция — пункт рейтинга (фрагмент начинается с регулярки),
  иначе фрагмент с регуляркой и числом, иначе первое вхождение («крупнейшие» в заголовке — не «Крупа»);
- `first` и `others` — `first` есть и стоит раньше любой из `others`, которые есть;
- `unless` — если совпало (во фрагменте `near` или во всём ответе), проверка не выполнена.

Отчёт — `build/eval/report-<время>.json` и `build/eval/latest.json`: ответы по шагам, вердикт, время, цена.
Порог точности (D-10) задаётся флагом `--min-accuracy`; пока эталоны не пересчитаны — не задаётся.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.agent import AskResult, build_agent, extract_numbers
from kp_analyst.config import REPO_ROOT

DEFAULT_CASES = REPO_ROOT / "eval" / "cases.toml"
REPORT_DIR = REPO_ROOT / "build" / "eval"
NUM_KINDS = ("rub", "count", "pct", "any")
_YEAR = re.compile(r"(19|20)\d\d")
_SEGMENT = re.compile(r"\n+|;\s+|(?<=[.!?])\s+(?=[А-ЯЁA-Z«\"(])")


@dataclass(frozen=True)
class Check:
    label: str = ""
    num: str = ""
    min: float = 0.0
    max: float = 0.0
    re: tuple[str, ...] = ()
    near: tuple[str, ...] = ()
    order: tuple[str, ...] = ()
    first: str = ""
    others: tuple[str, ...] = ()
    unless: str = ""


@dataclass(frozen=True)
class Variant:
    label: str
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class Step:
    question: str
    accept: tuple[Variant, ...]
    forbid: tuple[Check, ...] = ()
    trap: tuple[Check, ...] = ()
    bonus: tuple[Check, ...] = ()
    criterion: str = ""


@dataclass(frozen=True)
class Case:
    id: str
    steps: tuple[Step, ...]
    role: str = ""
    checked: str = ""
    note: str = ""  # что машинно не проверяется — решает человек по ответу в отчёте

    @property
    def question(self) -> str:
        return self.steps[0].question


@dataclass
class StepResult:
    question: str
    passed: bool
    verdict: str
    status: str
    answer: str
    numbers: list[float]
    seconds: float
    cost_rub: float
    model: str
    bonus: list[str] = field(default_factory=list)  # выполненные «плюсы»
    context: dict[str, Any] | None = None
    understood: dict[str, Any] | None = None
    unverified: list[str] = field(default_factory=list)
    passports: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CaseResult:
    id: str
    passed: bool
    verdict: str
    seconds: float
    cost_rub: float
    model: str
    steps: list[StepResult] = field(default_factory=list)

    @property
    def status(self) -> str:
        return ",".join(s.status for s in self.steps)


# --- разбор ---------------------------------------------------------------------------------------------------


def _strs(v: Any, where: str) -> tuple[str, ...]:
    items = [v] if isinstance(v, str) else list(v or [])
    for s in items:
        try:
            re.compile(s)
        except re.error as e:
            raise ValueError(f"{where}: плохая регулярка {s!r}: {e}") from e
    return tuple(str(s) for s in items)


def _check(raw: dict[str, Any], where: str) -> Check:
    known = {"label", "num", "min", "max", "re", "near", "order", "first", "others", "unless"}
    extra = set(raw) - known
    if extra:
        raise ValueError(f"{where}: неизвестные поля {sorted(extra)}")
    num = str(raw.get("num", ""))
    lo = float(raw.get("min", 0.0))
    hi = float(raw.get("max", 0.0))
    if num:
        if num not in NUM_KINDS:
            raise ValueError(f"{where}: num = {num!r}, ждём одно из {NUM_KINDS}")
        if "min" not in raw or "max" not in raw:
            raise ValueError(f"{where}: у числа нужны min и max")
        if lo > hi:
            raise ValueError(f"{where}: min > max в «{raw.get('label', '')}»")
    elif "min" in raw or "max" in raw:
        raise ValueError(f"{where}: min/max без num")
    c = Check(
        label=str(raw.get("label", "")),
        num=num,
        min=lo,
        max=hi,
        re=_strs(raw.get("re"), where),
        near=_strs(raw.get("near"), where),
        order=_strs(raw.get("order"), where),
        first=_strs(raw.get("first", ""), where)[0] if raw.get("first") else "",
        others=_strs(raw.get("others"), where),
        unless=_strs(raw.get("unless", ""), where)[0] if raw.get("unless") else "",
    )
    if not (c.num or c.re or c.near or c.order or c.first):
        raise ValueError(f"{where}: пустая проверка")
    return c


def _step(raw: dict[str, Any], where: str) -> Step:
    accept = []
    for i, v in enumerate(raw.get("accept", [])):
        checks = tuple(_check(c, f"{where} accept[{i}]") for c in v.get("checks", []))
        if not checks:
            raise ValueError(f"{where}: вариант accept[{i}] без проверок")
        accept.append(Variant(str(v.get("label", "")), checks))
    if not accept:
        raise ValueError(f"{where}: нет ни одного варианта accept")
    return Step(
        question=str(raw["question"]),
        accept=tuple(accept),
        forbid=tuple(_check(c, f"{where} forbid") for c in raw.get("forbid", [])),
        trap=tuple(_check(c, f"{where} trap") for c in raw.get("trap", [])),
        bonus=tuple(_check(c, f"{where} bonus") for c in raw.get("bonus", [])),
        criterion=str(raw.get("criterion", "")),
    )


def load_cases(path: Path = DEFAULT_CASES) -> list[Case]:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    cases = []
    for c in raw.get("case", []):
        cid = str(c["id"])
        steps = tuple(_step(s, f"{cid} шаг {i + 1}") for i, s in enumerate(c.get("step", [])))
        if not steps:
            raise ValueError(f"{cid}: нет ни одного шага")
        cases.append(Case(cid, steps, str(c.get("role", "")), str(c.get("checked", "")), str(c.get("note", ""))))
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("повторяются id кейсов")
    return cases


# --- проверка -------------------------------------------------------------------------------------------------


def answer_numbers(answer: str, kind: str = "any") -> list[float]:
    out = []
    for n in extract_numbers(answer, skip_trivial=False):
        if kind == "pct" and not n.percent:
            continue
        if kind in ("rub", "count") and n.percent:
            continue
        if not n.percent and _YEAR.fullmatch(n.raw.strip()):  # «в 2026 году» — год, а не сумма и не счёт
            continue
        out.append(n.candidates[0][0])
    return out


def segments(answer: str) -> list[str]:
    """Фрагменты ответа для `near`: строки, части через «;» и фразы."""
    return [s for s in _SEGMENT.split(answer) if s.strip()]


def _has(pattern: str, text: str) -> bool:
    return re.search(pattern, text, re.IGNORECASE) is not None


def _num_in(c: Check, text: str) -> bool:
    return any(c.min <= x <= c.max for x in answer_numbers(text, c.num))


def _pos(pattern: str, text: str) -> int | None:
    m = re.search(pattern, text, re.IGNORECASE)
    return m.start() if m else None


_ITEM_MARK = re.compile(r"^[\s\-–—•*·\d.)«\"]*")


def _item_pos(pattern: str, text: str) -> int | None:
    """Позиция пункта рейтинга: фрагмент, который начинается с регулярки (пункт списка — имя, затем значение);
    нет такого — фрагмент с регуляркой и числом; нет и его — первое вхождение."""
    spans: list[tuple[int, str]] = []
    start = 0
    for seg in _SEGMENT.split(text):
        at = text.find(seg, start)
        if at >= 0:
            start = at + len(seg)
            spans.append((at, seg))
    for at, seg in spans:
        body = seg[_ITEM_MARK.match(seg).end() :]  # type: ignore[union-attr]
        if re.match(pattern, body, re.IGNORECASE):
            return at
    for at, seg in spans:
        if _has(pattern, seg) and answer_numbers(seg):
            return at + (_pos(pattern, seg) or 0)
    return _pos(pattern, text)


def holds(c: Check, answer: str) -> bool:
    if c.near:
        return any(
            all(_has(p, s) for p in c.near)
            and (not c.num or _num_in(c, s))
            and all(_has(p, s) for p in c.re)
            and not (c.unless and _has(c.unless, s))
            for s in segments(answer)
        )
    if c.unless and _has(c.unless, answer):
        return False
    if c.num and not _num_in(c, answer):
        return False
    if not all(_has(p, answer) for p in c.re):
        return False
    if c.order:
        pos = [_item_pos(p, answer) for p in c.order]
        if any(p is None for p in pos) or pos != sorted(pos):  # type: ignore[type-var]
            return False
    if c.first:
        p0 = _pos(c.first, answer)
        if p0 is None:
            return False
        rest = [p for p in (_pos(o, answer) for o in c.others) if p is not None]
        if rest and min(rest) < p0:
            return False
    return True


def _name(c: Check) -> str:
    if c.label:
        return c.label
    if c.num:
        return f"{c.num} {c.min:g}–{c.max:g}"
    return "/".join(c.re or c.near or c.order or (c.first,))


def score_step(step: Step, answer: str) -> tuple[bool, str, list[str]]:
    """(засчитан, почему, выполненные «плюсы»)."""
    bonus = [_name(b) for b in step.bonus if holds(b, answer)]
    bad = [_name(f) for f in step.forbid if holds(f, answer)]
    if bad:
        return False, f"запрещено: {'; '.join(bad)}", bonus
    for v in step.accept:
        if all(holds(c, answer) for c in v.checks):
            return True, f"засчитано: {v.label}" if v.label else "засчитано", bonus
    trap = next((t for t in step.trap if holds(t, answer)), None)
    if trap is not None:
        return False, f"ловушка: {_name(trap)}", bonus
    # почему не прошёл ближайший вариант — первая невыполненная проверка каждого варианта
    missing = []
    for v in step.accept:
        miss = next(c for c in v.checks if not holds(c, answer))
        missing.append(f"{v.label + ': ' if v.label and len(step.accept) > 1 else ''}нет «{_name(miss)}»")
    return False, " | ".join(missing), bonus


def score(case: Case, answer: str) -> tuple[bool, str, list[float]]:
    """Одношаговый кейс: (засчитан, почему, числа ответа). Для цепочки — `run_cases`."""
    passed, verdict, _ = score_step(case.steps[0], answer)
    return passed, verdict, answer_numbers(answer)


# --- прогон ---------------------------------------------------------------------------------------------------

Ask = Callable[[str, str, dict[str, Any] | None], AskResult]


def run_case(case: Case, ask: Ask, run_id: str) -> CaseResult:
    context: dict[str, Any] | None = None
    steps: list[StepResult] = []
    for i, step in enumerate(case.steps):
        qid = f"eval-{run_id}-{case.id}" + (f"-{i + 1}" if len(case.steps) > 1 else "")
        res = ask(step.question, qid, context)
        passed, verdict, bonus = score_step(step, res.answer)
        steps.append(
            StepResult(
                step.question,
                passed,
                verdict,
                res.status,
                res.answer,
                answer_numbers(res.answer),
                res.seconds,
                res.cost_rub,
                res.model,
                bonus,
                context,
                res.understood,
                list(res.unverified),
                res.passports,
            )
        )
        if res.understood:  # как страница: ответ без расчёта контекст не меняет (D-32)
            context = res.understood
    failed = [i + 1 for i, s in enumerate(steps) if not s.passed]
    if len(steps) == 1:
        verdict = steps[0].verdict
    elif not failed:
        verdict = f"все {len(steps)} шага засчитаны"
    else:
        verdict = "; ".join(f"шаг {i}: {steps[i - 1].verdict}" for i in failed)
    return CaseResult(
        case.id,
        not failed,
        verdict,
        round(sum(s.seconds for s in steps), 2),
        round(sum(s.cost_rub for s in steps), 4),
        steps[-1].model,
        steps,
    )


def run_cases(cases: list[Case], ask: Ask, run_id: str) -> list[CaseResult]:
    return [run_case(c, ask, run_id) for c in cases]


def write_report(results: list[CaseResult], run_id: str, provider: str, out_dir: Path = REPORT_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    passed = sum(r.passed for r in results)
    seconds = sorted(r.seconds for r in results)
    report = {
        "run_id": run_id,
        "provider": provider,
        "cases": len(results),
        "passed": passed,
        "accuracy": round(passed / len(results), 4) if results else 0.0,
        "cost_rub": round(sum(r.cost_rub for r in results), 4),
        "total_seconds": round(sum(seconds), 1),
        "median_seconds": seconds[len(seconds) // 2] if seconds else 0.0,
        "max_seconds": seconds[-1] if seconds else 0.0,
        "results": [asdict(r) for r in results],
    }
    path = out_dir / f"report-{run_id}.json"
    text = json.dumps(report, ensure_ascii=False, indent=1)
    path.write_text(text, encoding="utf-8")
    (out_dir / "latest.json").write_text(text, encoding="utf-8")
    return path


def replay(report: dict[str, Any]) -> Ask:
    """Ответы прошлого прогона по question_id — чтобы пересчитать зачёт после правки критерия, не тратя денег."""
    saved: dict[str, list[dict[str, Any]]] = {r["id"]: r["steps"] for r in report["results"]}

    def ask(question: str, qid: str, context: dict[str, Any] | None) -> AskResult:
        rest = qid.removeprefix(f"eval-{report['run_id']}-")  # «O-01» или «O-08-2» (шаг цепочки)
        case_id, n = (rest, "1") if rest in saved else rest.rsplit("-", 1)
        s = saved[case_id][int(n) - 1]
        if s["question"] != question:
            raise ValueError(f"{case_id}: вопрос шага {n} изменился — пересчёт невозможен, нужен новый прогон")
        return AskResult(
            qid,
            s["status"],
            s["answer"],
            s.get("passports", []),
            s.get("unverified", []),
            understood=s.get("understood"),
            seconds=s["seconds"],
            cost_rub=s["cost_rub"],
            model=s["model"],
        )

    return ask


def rescore(cases: list[Case], report_path: Path) -> int:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    run_id = report["run_id"]
    ids = {r["id"] for r in report["results"]}
    results = run_cases([c for c in cases if c.id in ids], replay(report), run_id)
    path = write_report(results, f"{run_id}-rescored", report["provider"])
    for r in results:
        print(f"{'✓' if r.passed else '✗'} {r.id}  {r.verdict}")
    print(f"Итого: {sum(r.passed for r in results)} из {len(results)} (пересчёт {run_id}); отчёт — {path.name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Прогон кейсов eval через агента")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--only", action="append", help="id кейса; можно несколько")
    parser.add_argument("--provider", help="провайдер из config/providers.toml (по умолчанию — default_provider)")
    parser.add_argument("--min-accuracy", type=float, help="порог доли засчитанных кейсов (D-10); ниже — код 1")
    parser.add_argument(
        "--rescore", type=Path, help="отчёт прогона: пересчитать зачёт по сохранённым ответам, без вызова модели"
    )
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    if args.rescore:
        return rescore(cases, args.rescore)
    if args.only:
        cases = [c for c in cases if c.id in set(args.only)]
        if not cases:
            print(f"нет кейсов {args.only} в {args.cases}", file=sys.stderr)
            return 2
    agent = build_agent(args.provider)
    # провайдер в id прогона: параллельные прогоны на разных моделях не делят ни файл отчёта, ни id вопросов
    # (по id вопроса считается его расход и лимит на вопрос, I-20)
    run_id = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{agent.llm.provider_cfg.name}"
    results = []
    for case in cases:  # по одному, с печатью сразу: длинный прогон видно по ходу
        r = run_case(case, lambda q, qid, ctx: agent.ask(q, question_id=qid, context=ctx), run_id)
        results.append(r)
        mark = "✓" if r.passed else "✗"
        print(f"{mark} {r.id}  {r.verdict}  [{r.status}, {r.seconds:.1f} с, {r.cost_rub:.4f} ₽, {r.model}]", flush=True)
    path = write_report(results, run_id, agent.llm.provider_cfg.name)
    passed = sum(r.passed for r in results)
    cost = sum(r.cost_rub for r in results)
    secs = sum(r.seconds for r in results)
    print(f"Итого: {passed} из {len(results)}; {cost:.2f} ₽, {secs:.0f} с; отчёт — {path.relative_to(REPO_ROOT)}")
    if args.min_accuracy is not None and passed / len(results) < args.min_accuracy:
        print(f"ниже порога {args.min_accuracy:.0%}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
