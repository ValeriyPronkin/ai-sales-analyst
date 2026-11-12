"""Раннер eval: прогоняет кейсы из `eval/cases.toml` через агента и проверяет числа в ответе.

Кейс засчитан, если в ответе есть число из диапазона accept (и слова из requires). Диапазоны reject —
известные ошибки: они не валят верный ответ, а объясняют, почему кейс не засчитан.
Отчёт — `build/eval/report-<время>.json` и `build/eval/latest.json`: ответ, статус, время, цена.
Порог точности (D-10) задаётся флагом `--min-accuracy`; пока эталоны не пересчитаны — не задаётся.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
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


@dataclass(frozen=True)
class Range:
    label: str
    min: float
    max: float
    requires: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    id: str
    question: str
    accept: tuple[Range, ...]
    reject: tuple[Range, ...] = ()
    role: str = ""
    checked: str = ""


@dataclass
class CaseResult:
    id: str
    passed: bool
    verdict: str
    status: str
    answer: str
    numbers: list[float]
    seconds: float
    cost_rub: float
    model: str
    question: str = ""
    passports: list[dict[str, Any]] = field(default_factory=list)


def _ranges(raw: list[dict[str, Any]], where: str) -> tuple[Range, ...]:
    out = []
    for r in raw:
        lo, hi = float(r["min"]), float(r["max"])
        if lo > hi:
            raise ValueError(f"{where}: min > max в «{r.get('label')}»")
        out.append(Range(str(r.get("label", "")), lo, hi, tuple(r.get("requires", []))))
    return tuple(out)


def load_cases(path: Path = DEFAULT_CASES) -> list[Case]:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    cases = []
    for c in raw.get("case", []):
        if not c.get("accept"):
            raise ValueError(f"{c.get('id')}: нет ни одного диапазона accept")
        cases.append(
            Case(
                id=str(c["id"]),
                question=str(c["question"]),
                accept=_ranges(c["accept"], c["id"]),
                reject=_ranges(c.get("reject", []), c["id"]),
                role=str(c.get("role", "")),
                checked=str(c.get("checked", "")),
            )
        )
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("повторяются id кейсов")
    return cases


def answer_numbers(answer: str) -> list[float]:
    return [n.candidates[0][0] for n in extract_numbers(answer, skip_trivial=False)]


def score(case: Case, answer: str) -> tuple[bool, str, list[float]]:
    numbers = answer_numbers(answer)
    low = answer.lower()
    for r in case.accept:
        if any(r.min <= x <= r.max for x in numbers) and all(w.lower() in low for w in r.requires):
            return True, f"засчитано: {r.label}", numbers
    # Ловушка не перебивает верное число («с дублями было бы 7,07 млн, без них 5,39» — это плюс),
    # она объясняет, почему кейс не засчитан.
    for r in case.reject:
        hit = next((x for x in numbers if r.min <= x <= r.max), None)
        if hit is not None:
            return False, f"ловушка: {r.label} ({hit:,.0f})".replace(",", " "), numbers
    return False, "нет числа в допустимом диапазоне", numbers


Ask = Callable[[str, str], AskResult]


def run_cases(cases: list[Case], ask: Ask, run_id: str) -> list[CaseResult]:
    results = []
    for case in cases:
        res = ask(case.question, f"eval-{run_id}-{case.id}")
        passed, verdict, numbers = score(case, res.answer)
        results.append(
            CaseResult(
                case.id,
                passed,
                verdict,
                res.status,
                res.answer,
                numbers,
                res.seconds,
                res.cost_rub,
                res.model,
                case.question,
                res.passports,
            )
        )
    return results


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
        "median_seconds": seconds[len(seconds) // 2] if seconds else 0.0,
        "max_seconds": seconds[-1] if seconds else 0.0,
        "results": [asdict(r) for r in results],
    }
    path = out_dir / f"report-{run_id}.json"
    text = json.dumps(report, ensure_ascii=False, indent=1)
    path.write_text(text, encoding="utf-8")
    (out_dir / "latest.json").write_text(text, encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Прогон кейсов eval через агента")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--only", action="append", help="id кейса; можно несколько")
    parser.add_argument("--provider", help="провайдер из config/providers.toml (по умолчанию — default_provider)")
    parser.add_argument("--min-accuracy", type=float, help="порог доли засчитанных кейсов (D-10); ниже — код 1")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    if args.only:
        cases = [c for c in cases if c.id in set(args.only)]
        if not cases:
            print(f"нет кейсов {args.only} в {args.cases}", file=sys.stderr)
            return 2
    agent = build_agent(args.provider)
    run_id = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    results = run_cases(cases, lambda q, qid: agent.ask(q, question_id=qid), run_id)
    path = write_report(results, run_id, agent.llm.provider_cfg.name)

    for r in results:
        mark = "✓" if r.passed else "✗"
        print(f"{mark} {r.id}  {r.verdict}  [{r.status}, {r.seconds:.1f} с, {r.cost_rub:.4f} ₽, {r.model}]")
    passed = sum(r.passed for r in results)
    print(f"Итого: {passed} из {len(results)}; отчёт — {path.relative_to(REPO_ROOT)}")
    if args.min_accuracy is not None and passed / len(results) < args.min_accuracy:
        print(f"ниже порога {args.min_accuracy:.0%}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
