"""Агент: цикл с инструментом `query_revenue` и guard «числа без данных» (S4, D-29)."""

from kp_analyst.agent.loop import Agent, AskResult, build_agent, demo_mock_reply
from kp_analyst.agent.numbers import extract_numbers, unverified_numbers

__all__ = ["Agent", "AskResult", "build_agent", "demo_mock_reply", "extract_numbers", "unverified_numbers"]
