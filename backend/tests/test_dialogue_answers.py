"""Answering from conversations without a model: who said it, and when."""

from datetime import date

import pytest

from app.graph.base import GraphEvidence
from app.retrieval.dialogue import resolve_relative_time, speaker_turn
from app.retrieval.universal import _answerable_line, universal_evidence_answer

SESSION_1 = """1:56 pm on 8 May, 2023
Caroline: Hey Mel! Good to see you! How have you been?
Melanie: Hey Caroline! I'm swamped with the kids & work. What's up with you?
Caroline: I went to a LGBTQ support group yesterday and it was so powerful.
Melanie: Wow, that's cool, Caroline! What happened that was so awesome?
Caroline: The transgender stories were so inspiring! I was so happy for all the support.
Melanie: Thanks, Caroline. I'm reading Charlotte's Web to my kids, my favorite book as a kid."""
SESSION_2 = """1:14 pm on 25 May, 2023
Melanie: I ran a charity race for mental health last Saturday - it was really rewarding.
Caroline: Thanks, Melanie! That's awesome.
Melanie: My pets Oliver and Luna kept me company afterwards."""
EVIDENCE = [
    GraphEvidence("c1", SESSION_1, "document", "Session 1", "", score=40),
    GraphEvidence("c2", SESSION_2, "document", "Session 2", "", score=40),
]


def _answer(query):
    return universal_evidence_answer(query, EVIDENCE)


def test_speaker_turns_are_statements_not_key_value_literals():
    assert _answerable_line("Melanie: I ran a charity race for mental health last Saturday.")
    assert not _answerable_line("timeout: 30")
    assert speaker_turn("Owner: the payments team") is None


def test_when_question_is_answered_with_the_date_relative_to_the_session():
    result = _answer("When did Caroline go to the LGBTQ support group?")

    assert result["answer"].startswith("**7 May 2023**")
    assert "support group yesterday" in result["answer"]


def test_relative_weekday_is_anchored_to_the_session_date():
    result = _answer("When did Melanie run a charity race?")

    assert result["answer"].startswith("**the Saturday before 25 May 2023**")


def test_a_name_that_is_only_addressed_never_answers():
    result = _answer("What books has Melanie read?")

    assert "Charlotte's Web" in result["answer"]
    assert "Thanks, Melanie! That's awesome." not in result["answer"]
    # A later sentence of a turn keeps its speaker.
    assert "Melanie: I'm reading Charlotte's Web" in result["answer"]


def test_list_answer_names_the_pets():
    assert "Oliver and Luna" in _answer("What are Melanie's pets' names?")["answer"]


def test_question_about_the_wrong_person_is_not_answered_with_someone_elses_turn():
    result = _answer("What did Caroline realize after her charity race?")

    assert result["sufficient"] is False
    assert "Melanie" in result["answer"]
    assert "charity race for mental health" not in result["answer"]


@pytest.mark.parametrize(
    "said,expected",
    [
        ("We went camping yesterday", "7 May 2023"),
        ("I'm going camping next month", "June 2023"),
        ("I painted that last year", "2022"),
        ("We moved here two weeks ago", "the week of 24 April 2023"),
        ("Nothing relative here", ""),
    ],
)
def test_relative_time_resolution(said, expected):
    assert resolve_relative_time(said, date(2023, 5, 8)) == expected


CAMPING = [
    GraphEvidence(
        "k1",
        """2:00 pm on 25 May, 2023
Melanie: We're thinking about going camping next month.
Caroline: Where would you go camping, Melanie?""",
        "document",
        "Session 2",
        "",
        score=40,
    ),
    GraphEvidence(
        "k2",
        """3:00 pm on 20 July, 2023
Melanie: I'll always remember our camping trip last year when we saw the meteor shower.
Melanie: Which camping gear do you use?""",
        "document",
        "Session 9",
        "",
        score=40,
    ),
]


def test_a_dated_answer_keeps_only_the_turns_that_date_it():
    result = universal_evidence_answer("When is Melanie planning on going camping?", CAMPING)
    lines = result["answer"].splitlines()

    assert lines[0] == "**June 2023**"
    assert "camping next month" in lines[1]
    assert len(lines) <= 3


def test_questions_asked_in_a_conversation_are_not_evidence():
    result = universal_evidence_answer("What camping trips has Melanie been on?", CAMPING)

    assert "meteor shower" in result["answer"]
    assert "Which camping gear do you use?" not in result["answer"]
