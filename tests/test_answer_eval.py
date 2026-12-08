import re

import pytest

from czech_data_agent.agent import Answer, ToolCall
from czech_data_agent.answer_eval import Case, grade, load_cases, number_pattern


@pytest.mark.parametrize(
    "number, text, ok",
    [
        (28809, "dokončeno 28 809 bytů", True),
        (28809, "dokončeno 28 809 bytů", True),
        (28809, "dokončeno 28809 bytů", True),
        (28809, "dokončeno 128 809 bytů", False),
        (28809, "dokončeno 28 8090 bytů", False),
        (12.5, "podíl 12,5 %", True),
        (1337, "1 337 automatů", True),
    ],
)
def test_number_pattern(number, text, ok):
    assert bool(re.search(number_pattern(number), text)) is ok


def test_grade_checks_numbers_words_and_source():
    case = Case("?", numbers=[5914], words=["Jih"], source="casovy-vyvoj-psu")
    answer = Answer(
        "Nejvíc psů měl obvod Ostrava-Jih: 5 914.",
        [ToolCall("query_data", {"distribution": "https://x/casovy-vyvoj-psu.csv"})],
    )
    graded = grade(case, answer, 1.0)
    assert graded.correct and graded.source_used
    assert grade(case, Answer("Poruba 3 460"), 1.0).missing == ["5914", "Jih"]


def test_cases_load():
    assert len(load_cases()) >= 5
