"""Evaluate whole answers: does the agent reach the right numbers, from the right dataset?

Each case in eval/answer_questions.json gives the question, the numbers a correct answer must
contain (computed beforehand from the data with query_data), optional words, and a regex for
the dataset or distribution that holds the answer. Grading is deterministic, so a run costs
only the agent's own tokens.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .agent import Agent, Answer

CASES = Path(__file__).resolve().parents[2] / "eval" / "answer_questions.json"


@dataclass
class Case:
    question: str
    numbers: list[float] = field(default_factory=list)
    words: list[str] = field(default_factory=list)
    source: str = ""


@dataclass
class Graded:
    case: Case
    answer: Answer
    seconds: float
    missing: list[str]
    source_used: bool

    @property
    def correct(self) -> bool:
        return not self.missing


def load_cases(path: Path = CASES) -> list[Case]:
    return [Case(**c) for c in json.loads(path.read_text())]


def number_pattern(n: float) -> str:
    """28809 matches '28809', '28 809', '28 809' (nbsp) and '28.809'; 12.5 matches '12,5'."""
    whole, _, decimals = f"{n:f}".rstrip("0").rstrip(".").partition(".")
    groups = []
    while len(whole) > 3:
        whole, groups = whole[:-3], [whole[-3:], *groups]
    body = r"[\s  .,]?".join([whole, *groups])
    if decimals:
        body += r"[.,]" + decimals
    return rf"(?<![\d.,]){body}(?![\d])"


def grade(case: Case, answer: Answer, seconds: float) -> Graded:
    missing = [str(n) for n in case.numbers if not re.search(number_pattern(n), answer.text)]
    missing += [w for w in case.words if not re.search(w, answer.text, re.IGNORECASE)]
    evidence = answer.text + json.dumps([c.args for c in answer.tool_calls], ensure_ascii=False)
    source_used = bool(case.source and re.search(case.source, evidence))
    return Graded(case, answer, seconds, missing, source_used)


async def evaluate(agent: Agent, cases: list[Case], on_case=None) -> list[Graded]:
    results = []
    for i, case in enumerate(cases):
        start = time.monotonic()
        answer = await agent.ask(case.question, thread=f"eval-{i}")
        graded = grade(case, answer, time.monotonic() - start)
        results.append(graded)
        if on_case:
            on_case(graded)
    return results
