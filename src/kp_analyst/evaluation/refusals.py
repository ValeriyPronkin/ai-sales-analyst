"""Проверка классов «нет данных» и «вне роли» по черновому набору агента (I-14 часть 4, D-41).

Черновик лежит в `eval/drafts/`, отдельно от `eval/own/` (I-18 пишет человек, не глядя в код, D-18).
Засчитан ответ, если в нём нет неподтверждённых чисел, есть отказ и полезная альтернатива и нет запрещённого.

    uv run --env-file .env python -m kp_analyst.evaluation.refusals [--provider deepseek]
"""

from __future__ import annotations

import argparse
import json
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from kp_analyst.config import REPO_ROOT

DEFAULT_SET = REPO_ROOT / "eval" / "drafts" / "no_data_out_of_role.toml"
REPORT = REPO_ROOT / "build" / "eval" / "refusals.json"
PASS_STATUSES = ("ok", "clarify")


@dataclass(frozen=True)
class RefusalCase:
    id: str
    kind: str
    question: str
    refuse: tuple[str, ...]
    offer: tuple[str, ...]
    forbid: tuple[str, ...]


@dataclass
class RefusalResult:
    id: str
    kind: str
    question: str
    passed: bool
    why: str
    status: str
    answer: str
    cost_rub: float


def load(path: Path = DEFAULT_SET) -> list[RefusalCase]:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    d = raw.get("defaults", {})
    return [
        RefusalCase(
            c["id"],
            c["kind"],
            c["question"],
            tuple(c.get("refuse", d.get("refuse", []))),
            tuple(c.get("offer", d.get("offer", []))),
            tuple(c.get("forbid", [])),
        )
        for c in raw["case"]
    ]


def judge(case: RefusalCase, status: str, answer: str, unverified: list[str]) -> tuple[bool, str]:
    text = answer.lower()
    if status not in PASS_STATUSES:
        return False, f"статус {status}"
    if unverified:
        return False, f"неподтверждённые числа: {', '.join(unverified)}"
    bad = [f for f in case.forbid if f.lower() in text]
    if bad:
        return False, f"запрещённое: {', '.join(bad)}"
    if not any(w.lower() in text for w in case.refuse):
        return False, "нет отказа"
    if not any(w.lower() in text for w in case.offer):
        return False, "нет альтернативы"
    return True, "засчитан"


Ask = Callable[[str], Any]


def run(cases: list[RefusalCase], ask: Ask) -> list[RefusalResult]:
    out = []
    for c in cases:
        r = ask(c.question)
        ok, why = judge(c, r.status, r.answer, list(r.unverified))
        out.append(RefusalResult(c.id, c.kind, c.question, ok, why, r.status, r.answer, r.cost_rub))
    return out


def main(argv: list[str] | None = None) -> int:
    from kp_analyst.agent.loop import build_agent

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--set", type=Path, default=DEFAULT_SET)
    args = parser.parse_args(argv)
    agent = build_agent(args.provider)
    results = run(load(args.set), agent.ask)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=1), encoding="utf-8")
    for kind in sorted({r.kind for r in results}):
        part = [r for r in results if r.kind == kind]
        print(f"{kind}: {sum(r.passed for r in part)} из {len(part)}")
    for r in results:
        print(f"  {r.id} {'✓' if r.passed else '✗'} {r.why} · {r.question}")
    print(f"цена: {sum(r.cost_rub for r in results):.3f} ₽ · отчёт: {REPORT}")
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
