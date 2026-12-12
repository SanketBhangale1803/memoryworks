from datetime import date

from app.ingestion.relative_dates import ground_dates, session_date
from app.ingestion.transcripts import source_chunks


def test_relative_dates_follow_the_session_calendar():
    anchor = session_date("4:30 pm on 1 March, 2024")
    assert anchor == date(2024, 3, 1)
    assert (
        ground_dates("Yesterday and tomorrow", anchor)
        == "Yesterday (29 February 2024) and tomorrow (2 March 2024)"
    )
    assert ground_dates("last week", anchor) == "last week (19 February 2024 to 25 February 2024)"
    assert (
        ground_dates("two weekends ago", anchor)
        == "two weekends ago (17 February 2024 to 18 February 2024)"
    )
    assert ground_dates("next month", date(2023, 12, 2)) == "next month (January 2024)"
    assert ground_dates("last week of May", anchor) == "last week of May"
    assert ground_dates("yesterday", session_date("undated")) == "yesterday"


def test_transcript_keeps_relative_phrase_and_absolute_date_with_the_turn():
    stamp = "2025-01-01T23:45:00-08:00"
    chunks = source_chunks(
        f"{stamp}\nKay: Arrived yesterday.\nKai: See you next Friday.",
        {"date_time": stamp, "dia_ids": ["a", "b"]},
    )
    assert chunks[0].text.splitlines() == [
        stamp,
        "Kay: Arrived yesterday (31 December 2024).",
        "Kai: See you next Friday (3 January 2025).",
    ]
