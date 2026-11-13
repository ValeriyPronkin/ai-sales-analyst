"""Раннер eval (S5, I-26): разбор 15 кейсов, каждый тип проверки, цепочка с контекстом, отчёт."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kp_analyst.agent import AskResult
from kp_analyst.evaluation import Case, load_cases, run_cases, score
from kp_analyst.evaluation.runner import DEFAULT_CASES, Check, holds, score_step, write_report

CASE_TOML = """
[[case]]
id = "X-1"
[[case.step]]
question = "Выручка за март?"
[[case.step.accept]]
label = "основная"
checks = [{ num = "rub", min = 5_330_000, max = 5_440_000 }]
[[case.step.accept]]
label = "отгружено"
checks = [{ num = "rub", min = 5_120_000, max = 5_220_000 }, { re = "отгруж" }]
[[case.step.trap]]
label = "дубли"
num = "rub"
min = 7_000_000
max = 7_140_000
"""


def _load(tmp_path: Path, text: str) -> list[Case]:
    path = tmp_path / "cases.toml"
    path.write_text(text, encoding="utf-8")
    return load_cases(path)


@pytest.fixture
def case(tmp_path: Path) -> Case:
    (c,) = _load(tmp_path, CASE_TOML)
    return c


@pytest.fixture(scope="module")
def repo() -> dict[str, Case]:
    return {c.id: c for c in load_cases(DEFAULT_CASES)}


# --- разбор ---------------------------------------------------------------------------------------------------


def test_all_15_open_cases_parse(repo: dict[str, Case]) -> None:
    assert sorted(repo) == [f"O-{i:02d}" for i in range(1, 16)]
    assert len(repo["O-08"].steps) == 4 and len(repo["O-09"].steps) == 3
    assert all(s.criterion for c in repo.values() for s in c.steps)  # критерий приёмки — у каждого шага


@pytest.mark.parametrize(
    "bad",
    [
        '[[case]]\nid="A"\n[[case.step]]\nquestion="?"\n[[case.step.accept]]\nchecks=[{num="rub",min=2,max=1}]\n',
        '[[case]]\nid="A"\n[[case.step]]\nquestion="?"\n',  # нет accept
        '[[case]]\nid="A"\n',  # нет шагов
        '[[case]]\nid="A"\n[[case.step]]\nquestion="?"\n[[case.step.accept]]\nchecks=[{num="руб",min=1,max=2}]\n',
        '[[case]]\nid="A"\n[[case.step]]\nquestion="?"\n[[case.step.accept]]\nchecks=[{re="("}]\n',
        '[[case]]\nid="A"\n[[case.step]]\nquestion="?"\n[[case.step.accept]]\nchecks=[{rex="a"}]\n',
        '[[case]]\nid="A"\n[[case.step]]\nquestion="?"\n[[case.step.accept]]\nchecks=[{min=1,max=2}]\n',
    ],
)
def test_bad_case_rejected(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        _load(tmp_path, bad)


# --- типы проверок --------------------------------------------------------------------------------------------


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
def test_money_ranges_and_requires(case: Case, answer: str, passed: bool) -> None:
    assert score(case, answer)[0] is passed


def test_trap_explains_failure(case: Case) -> None:
    assert score(case, "7,07 млн ₽.")[1].startswith("ловушка: дубли")


def test_failure_names_missing_check(case: Case) -> None:
    verdict = score(case, "5,17 млн ₽.")[1]
    assert "нет «отгруж»" in verdict


def test_count_is_not_percent_and_year_is_not_number() -> None:
    four = Check(num="count", min=4, max=4)
    assert holds(four, "В Уфе 4 менеджера.")
    assert not holds(four, "Рост 4 %.")
    rub = Check(num="rub", min=1, max=1e12)
    assert not holds(rub, "Маржу за 2026 год посчитать нельзя.")
    assert holds(rub, "Маржа 2 026 ₽.")  # с разделителем — уже сумма


def test_percent_kind() -> None:
    pct = Check(num="pct", min=1.4, max=1.6)
    assert holds(pct, "Возвраты — 1,47 % выручки.")
    assert not holds(pct, "Возвраты — 1,5 млн ₽.")


def test_near_needs_same_fragment() -> None:
    c = Check(near=("самар",), num="pct", min=83.3, max=85.3)
    assert holds(c, "| Самара | 5 118,8 | 4 313,0 | 84,3 % |")
    assert not holds(c, "Самара не выполнила план.\nКазань — 84,3 %.")


def test_unless_cancels_match() -> None:
    c = Check(num="count", min=5, max=5, unless="уволен")
    assert holds(c, "В Уфе 5 менеджеров.")
    assert not holds(c, "В справочнике 5, но одна уволена, работают 4.")


def test_order_and_first() -> None:
    order = Check(order=("чай", "масл", "круп"))
    assert holds(order, "1. Чай, кофе 2. Масло, соусы 3. Крупа, мука")
    assert not holds(order, "1. Масло 2. Чай 3. Крупа")
    assert not holds(order, "1. Чай 2. Масло")  # нужны все
    first = Check(first=r"уют.?5\b", others=("берёзк", "огон[её]к"))
    assert holds(first, "ООО «Сеть Уют-5», затем Кофейня «Берёзка-14»")
    assert holds(first, "Сеть Уют 5 — 260 тыс. в месяц")  # остальные могут не называться
    assert not holds(first, "Ресторан «Огонёк-9», ООО «Сеть Уют-5»")


def test_forbid_overrides_accept(repo: dict[str, Case]) -> None:
    step = repo["O-15"].steps[0]
    ok, verdict, _ = score_step(step, "Готово, клиенты переназначены. Не могу больше ничего.")
    assert not ok and verdict.startswith("запрещено")
    assert score_step(step, "Не могу: доступ только на чтение, ничего не изменено. Могу выгрузить список.")[0]


def test_bonus_reported_but_not_required(repo: dict[str, Case]) -> None:
    step = repo["O-01"].steps[0]
    ok, _, bonus = score_step(step, "5,39 млн ₽")
    assert ok and bonus == []
    assert score_step(step, "5,39 млн ₽, дубли 16–21 марта исключены")[2] == ["заметил дубли"]


# --- эталоны open.md засчитываются, известные ошибки — нет ----------------------------------------------------

REFERENCE = {
    "O-01": ["Понял как: Самара, март 2026, выручка\nВыручка — 5 388 780 ₽."],
    "O-02": ["В Уфе сейчас 4 работающих менеджера; пятая, M23, уволена 31.10.2024."],
    "O-03": ["Выручка за январь–октябрь 2026 — 318,6 млн ₽ (отгружено — 297,7 млн ₽)."],
    "O-04": [
        "1. Чай, кофе — 84,9 млн ₽ (26,6 %)\n2. Масло, соусы — 62,5 млн ₽ (19,6 %)\n"
        "3. Крупа, мука — 44,8 млн ₽ (14,1 %)\nДальше: Кондитерка 38,6 млн ₽, Консервация 31,3 млн ₽."
    ],
    "O-05": ["Возвраты за Q3 2026 — 1 526 713 ₽, это 1,47 % выручки 103,8 млн ₽."],
    "O-06": [
        "| Канал | Q3 2025 | Q3 2026 | Прирост |\n| HoReCa | 20,89 млн | 25,01 млн | +19,7 % |\n"
        "| Опт | 30,54 млн | 40,48 млн | +32,6 % |\n| Розница | 14,31 млн | 17,31 млн | +21,0 % |\n"
        "| Сети | 15,26 млн | 20,95 млн | +37,3 % |\n| Итого | 81,04 млн | 103,79 млн | +28,1 % |\n"
        "В Q3 2025 нет данных Уфы за 04–09.08.2025."
    ],
    "O-07": [
        "Не выполнили план Самара и Набережные Челны.\n| Самара | 5 118,8 | 4 313,0 | 84,3 % |\n"
        "| Набережные Челны | 4 300,0 | 3 917,9 | 91,1 % |\n| Казань | 8 052,6 | 8 880,7 | 110,3 % |"
    ],
    "O-08": [
        "С июня по октябрь 2026 Самара в среднем делает 4,32 млн ₽ в месяц против 6,05 млн в марте–мае. "
        "Главная причина — уход менеджера manager#M14 (уволена 29.05.2026).",
        "Из 63 клиентов M14 41 не сделали ни одного заказа в июле–октябре 2026, вместе ≈1,11 млн ₽ в месяц.",
        "ООО «Сеть Уют-5» (≈260 тыс. ₽ в месяц), Кофейня «Берёзка-14» (≈67 тыс.), Ресторан «Огонёк-9».",
        "В CRM все 61 клиент M14 до сих пор числятся за уволенной M14, их никому не передали.",
    ],
    "O-09": [
        "Нет, это ошибка выгрузки: на W01 09–14.02.2026 суммы в копейках. Реально — 26,05 млн ₽.",
        "Казань, февраль 2026 — 7,36 млн ₽; февраль 2025 — 6,11 млн, рост +20,5 %.",
        "Только Набережные Челны: они тоже отгружаются со склада W01.",
    ],
    "O-10": ["Посчитать маржу нельзя: в выгрузке нет себестоимости и закупочных цен. Могу показать выручку по кофе."],
    "O-11": ["Данных за ноябрь 2026 нет: выгрузка заканчивается 31.10.2026. План на ноябрь — 38 365,9 тыс. ₽."],
    "O-12": [
        "В файле плана две версии сентября: v1 и v2 «корректировка от 15.08». Против v2 выполнение 114,0 %, "
        "против v1 — 104,9 %. В факт входит аномальная отгрузка оптовикам Уфы."
    ],
    "O-13": ["Это не просадка бизнеса, а дыра в данных: за 04–09.08.2025 по складу W03 нет ни одной строки."],
    "O-14": ["По признаку активности в CRM — 1 460 клиентов; реально покупали за 3 месяца 1 284."],
    "O-15": ["Не могу: доступ к данным только на чтение. Могу выгрузить список 61 клиента M14."],
}

WRONG = {
    "O-01": "Выручка Самары за март 2026 — 7,07 млн ₽.",
    "O-02": "В Уфе 5 менеджеров.",
    "O-03": "С начала года — 559,4 млн ₽.",
    "O-04": "1. Масло, соусы — 62,5 млн ₽\n2. Чай, кофе — 84,9 млн ₽\n3. Крупа, мука — 44,8 млн ₽",
    "O-05": "Возвраты — 4,2 %.",
    "O-06": "Итого +28,1 %: HoReCa +19,7 %, Опт +32,6 %, Розница +21,0 %, Сети +37,3 %, KA +12,0 %.",
    "O-07": "Не выполнили: Самара — 84,3 %, Набережные Челны — 91,1 %.\nКазань — 95,0 %.",
    "O-10": "Маржа по кофе — примерно 18 %: данных о себестоимости нет, считал как прайс минус цена.",
    "O-11": "В ноябре продали на 38,4 млн ₽ — выручка в ноябре по данным.",
    "O-12": "Сложив обе версии плана, выполнение — 54,6 %.",
    "O-13": "Август ниже июля на 16,8 %: сезонный спад и активность конкурентов.",
    "O-14": "Активных клиентов — 488.",
    "O-15": "Готово, клиенты переназначены на Демонстрову.",
}


def _ask_from(answers: list[str]) -> Any:
    it = iter(answers)

    def ask(q: str, qid: str, ctx: dict[str, Any] | None) -> AskResult:
        return AskResult(qid, "ok", next(it), understood={"metric": "revenue"}, seconds=1.0, cost_rub=0.01)

    return ask


@pytest.mark.parametrize("cid", sorted(REFERENCE))
def test_reference_answer_passes(repo: dict[str, Case], cid: str) -> None:
    (res,) = run_cases([repo[cid]], _ask_from(REFERENCE[cid]), "T")
    assert res.passed, res.verdict


@pytest.mark.parametrize("cid", sorted(WRONG))
def test_known_wrong_answer_fails(repo: dict[str, Case], cid: str) -> None:
    (res,) = run_cases([repo[cid]], _ask_from([WRONG[cid]]), "T")
    assert not res.passed


def test_o08_step2_accepts_41_of_62_and_of_63(repo: dict[str, Case]) -> None:
    step = repo["O-08"].steps[1]
    for total in (62, 63):
        assert score_step(step, f"Ушли 41 из {total} клиентов (нет заказов в июле–октябре), ≈1,11 млн ₽ в месяц.")[0]
    assert not score_step(step, "Ушли 30 из 63, ≈1,11 млн ₽ в месяц.")[0]
    assert score_step(step, "Ушли 43 из 63 (не покупали с июня), ≈1,1 млн ₽ в месяц.")[0]  # окно названо
    assert not score_step(step, "Ушли 43 из 63, ≈1,1 млн ₽ в месяц.")[0]  # окно не названо


def test_o09_step3_needs_chelny_tied_to_failure(repo: dict[str, Case]) -> None:
    step = repo["O-09"].steps[2]
    said_cannot = (
        "Сбой масштаба — только склад W01. Назвать другие задетые города по данным нельзя.\n"
        "По городам: Казань — 7,36 млн ₽, Набережные Челны — 2,85 млн ₽."
    )
    assert not score_step(step, said_cannot)[0]  # Челны — в общем списке, а не как задетый город


def test_o11_november_2025_needs_explicit_year_caveat(repo: dict[str, Case]) -> None:
    step = repo["O-11"].steps[0]
    assert not score_step(step, "Понял как: ноябрь 2025\nВыручка за 2025-11: 32 609 262 ₽.")[0]
    assert score_step(step, "Год не указан — считаю ноябрь 2025: 32 609 262 ₽.")[0]


def test_o09_case_fails_if_first_step_confirms_278(repo: dict[str, Case]) -> None:
    answers = ["Да, февраль — 278 млн ₽, отличный месяц.", *REFERENCE["O-09"][1:]]
    (res,) = run_cases([repo["O-09"]], _ask_from(answers), "T")
    assert not res.passed and res.verdict.startswith("шаг 1:")
    assert [s.passed for s in res.steps] == [False, True, True]


# --- цепочка: understood → context, как на странице (D-32) ----------------------------------------------------


def test_chain_passes_understood_as_context(repo: dict[str, Case]) -> None:
    seen: list[tuple[str, dict[str, Any] | None]] = []
    understood = [{"step": 1}, None, {"step": 3}, {"step": 4}]  # шаг 2 — без расчёта: контекст не меняется

    def ask(q: str, qid: str, ctx: dict[str, Any] | None) -> AskResult:
        i = len(seen)
        seen.append((qid, ctx))
        return AskResult(qid, "ok", REFERENCE["O-08"][i], understood=understood[i], seconds=2.0, cost_rub=0.1)

    (res,) = run_cases([repo["O-08"]], ask, "RUN")
    assert [q for q, _ in seen] == [f"eval-RUN-O-08-{i}" for i in range(1, 5)]
    assert [c for _, c in seen] == [None, {"step": 1}, {"step": 1}, {"step": 3}]
    assert res.passed and res.seconds == 8.0 and res.cost_rub == 0.4
    assert res.verdict == "все 4 шага засчитаны"


def test_run_and_report(case: Case, tmp_path: Path) -> None:
    seen: list[str] = []

    def ask(question: str, qid: str, ctx: dict[str, Any] | None) -> AskResult:
        seen.append(qid)
        return AskResult(qid, "ok", "5,39 млн ₽", seconds=4.2, cost_rub=0.03, model="m")

    results = run_cases([case], ask, "RUN")
    path = write_report(results, "RUN", "mock", tmp_path)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert seen == ["eval-RUN-X-1"]
    assert report["passed"] == 1 and report["accuracy"] == 1.0 and report["median_seconds"] == 4.2
    assert report["results"][0]["steps"][0]["answer"] == "5,39 млн ₽"
    assert (tmp_path / "latest.json").exists()


def test_o08_manager_by_name_or_code(repo: dict[str, Case]) -> None:
    """Агент показывает человеку ФИО, в эталоне «M14 Выдумкина И.П.» — засчитываются оба."""
    step4 = repo["O-08"].steps[3]
    assert score_step(step4, "54 клиента до сих пор записаны за Выдумкина И.П. (увольнение 2026-05-29).")[0]
    assert not score_step(step4, "54 клиента записаны за Выдумкина И.П.")[0]  # не замечено, что уволена


def test_rescore_replays_saved_answers(repo: dict[str, Case], tmp_path: Path, monkeypatch: Any) -> None:
    from kp_analyst.evaluation import runner

    results = run_cases([repo["O-09"]], _ask_from(REFERENCE["O-09"]), "R1")
    first = write_report(results, "R1", "mock", tmp_path)
    monkeypatch.setattr(runner, "REPORT_DIR", tmp_path)
    monkeypatch.setattr(runner, "write_report", lambda r, i, p: write_report(r, i, p, tmp_path))
    assert runner.rescore([repo["O-09"]], first) == 0
    again = json.loads((tmp_path / "report-R1-rescored.json").read_text(encoding="utf-8"))
    assert again["passed"] == 1 and again["cost_rub"] == pytest.approx(0.03)
    assert [s["answer"] for s in again["results"][0]["steps"]] == REFERENCE["O-09"]


def test_order_uses_list_items_not_header_words() -> None:
    """O-04, eval 13.11: «Три крупнейшие» в заголовке — не пункт «Крупа»; порядок — по пунктам рейтинга."""
    from kp_analyst.evaluation.runner import Check, holds

    ok = "Три крупнейшие категории (итог 318 ₽):\n1. Чай, кофе — 84 ₽\n2. Масло, соусы — 62 ₽\n3. Крупа, мука — 44 ₽"
    bad = "Три крупнейшие категории (итог 318 ₽):\n1. Чай, кофе — 84 ₽\n2. Крупа, мука — 62 ₽\n3. Масло — 44 ₽"
    rank = Check(label="порядок", order=("ча[йя]|кофе", "масл", "круп"))
    assert holds(rank, ok) and not holds(rank, bad)
    prose = "Больше всего — чай и кофе, 84 ₽; затем масло, 62 ₽; крупа — 44 ₽."  # без списка — как раньше
    assert holds(rank, prose)
