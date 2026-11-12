"""S5: раннер eval — разбор кейсов, проверка ответа по диапазонам, отчёт."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kp_analyst.agent import AskResult
from kp_analyst.evaluation import Case, load_cases, run_cases, score
from kp_analyst.evaluation.runner import DEFAULT_CASES, write_report

CASE_TOML = """
[[case]]
id = "X-1"
question = "Выручка за март?"
[[case.accept]]
label = "основная"
min = 5_330_000
max = 5_440_000
[[case.accept]]
label = "отгружено"
min = 5_120_000
max = 5_220_000
requires = ["отгруж"]
[[case.reject]]
label = "дубли"
min = 7_000_000
max = 7_140_000
"""


@pytest.fixture
def case(tmp_path: Path) -> Case:
    path = tmp_path / "cases.toml"
    path.write_text(CASE_TOML, encoding="utf-8")
    (c,) = load_cases(path)
    return c


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        ("Выручка Самары за 2026-03 — 5 388 779,52 ₽.", True),
        ("Около 5,39 млн ₽; дубли на 2 551 723 ₽ исключены.", True),
        ("5,17 млн ₽, если считать только отгруженные.", True),
        ("5,17 млн ₽.", False),  # вариант без оговорки «отгружено»
        ("Без дублей 5,39 млн ₽, с ними было бы 7,07 млн.", True),  # ловушка не перебивает верное число
        ("7,07 млн ₽.", False),
        ("4,8 млн ₽.", False),
        ("Данных нет.", False),
    ],
)
def test_score(case: Case, answer: str, passed: bool) -> None:
    assert score(case, answer)[0] is passed


def test_trap_explains_failure(case: Case) -> None:
    assert score(case, "7,07 млн ₽.")[1].startswith("ловушка: дубли")


def test_repo_cases_parse_and_reference_is_inside_accept() -> None:
    cases = {c.id: c for c in load_cases(DEFAULT_CASES)}
    o1 = cases["O-01"]
    assert score(o1, "5 388 780 ₽")[0]  # эталон из eval/open.md попадает в свой диапазон
    assert not score(o1, "7 070 000 ₽")[0]


def test_bad_range_rejected(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text('[[case]]\nid="A"\nquestion="?"\n[[case.accept]]\nmin=2\nmax=1\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_cases(path)


def test_run_and_report(case: Case, tmp_path: Path) -> None:
    seen: list[str] = []

    def ask(question: str, qid: str) -> AskResult:
        seen.append(qid)
        return AskResult(qid, "ok", "5,39 млн ₽", seconds=4.2, cost_rub=0.03, model="m")

    results = run_cases([case], ask, "RUN")
    path = write_report(results, "RUN", "mock", tmp_path)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert seen == ["eval-RUN-X-1"]
    assert report["passed"] == 1 and report["accuracy"] == 1.0 and report["median_seconds"] == 4.2
    assert (tmp_path / "latest.json").exists()
