"""Раннер внутреннего экзамена `eval/` (D-1, D-10): кейсы → агент → проверка чисел → отчёт."""

from kp_analyst.evaluation.runner import Case, CaseResult, load_cases, run_cases, score

__all__ = ["Case", "CaseResult", "load_cases", "run_cases", "score"]
