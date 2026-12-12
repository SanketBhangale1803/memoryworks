import json

from app.core.config import settings
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.ingestion.extractors import chunk_document
from app.ingestion.transcripts import source_chunks


def record(graph, turns, stamp="1:00 pm on 1 June, 2024"):
    service = IngestionService(graph, HCAGAdapter(graph))
    project = service.create_project("Field notes")
    ids = [f"turn-{n}" for n in range(len(turns))]
    service.ingest_item(
        project,
        "document",
        "Review",
        "\n".join([stamp, *turns]),
        metadata={"transcript": {"date_time": stamp, "dia_ids": ids}},
    )
    return graph.list_nodes(project, "KnowledgeChunk")


def test_transcript_preserves_turns_context_and_captions(graph):
    message = "sample " * 900 + "[Image: snow on the ridge]"
    turns = ["Jordan: " + message, "Maya: Which ridge?"] * 4
    chunks = record(graph, turns)
    assert len(chunks) > 1
    seen = []
    for chunk in chunks:
        meta = json.loads(chunk["metadata_json"])
        assert chunk["text"].splitlines()[0] == meta["session_date_time"]
        assert chunk["text"].splitlines()[1].startswith(("Jordan: ", "Maya: "))
        assert "June" in meta["section"]
        assert "june" in chunk["search_terms"]
        assert all(name.lower() in chunk["search_terms"] for name in meta["speakers"])
        if "Jordan" in meta["speakers"]:
            assert message in chunk["text"]
        seen.extend(meta["dia_ids"])
    assert seen == [f"turn-{n}" for n in range(8)]


def test_transcript_cap_keeps_line_ids_aligned(graph, monkeypatch):
    monkeypatch.setattr(settings, "max_chunks_per_source", 1)
    chunks = record(graph, [f"Rae: Item {n} " + "notes " * 80 for n in range(12)])
    assert len(chunks) == 1
    meta = json.loads(chunks[0]["metadata_json"])
    assert meta["line_start"] == 2
    assert meta["dia_ids"] == [f"turn-{n}" for n in range(meta["line_end"] - 1)]
    assert "Item 11" not in chunks[0]["text"]


def test_keep_a_question_with_its_reply_at_a_chunk_boundary(graph):
    turns = [
        "Rae: " + "notes " * 450,
        "Kay: What did you see?",
        "Rae: " + "trees " * 40,
    ]
    chunks = record(graph, turns)
    assert [json.loads(chunk["metadata_json"])["dia_ids"] for chunk in chunks] == [
        ["turn-0"],
        ["turn-1", "turn-2"],
    ]


def test_neighboring_exchange_keeps_original_turn_ids_and_token_cap(graph):
    turns = [f"Ari: Update {number} " + "note " * 50 for number in range(12)]
    chunks = record(graph, turns)
    first, second = (json.loads(chunk["metadata_json"]) for chunk in chunks)
    assert first["dia_ids"][-2:] == second["dia_ids"][:2]
    assert second["line_start"] == first["line_end"] - 1
    assert second["line_end"] == len(turns) + 1
    for chunk in chunks:
        meta = json.loads(chunk["metadata_json"])
        assert meta["token_count"] <= 480
        assert chunk["text"].splitlines()[1:] == [
            turn.strip() for turn in turns[meta["line_start"] - 2 : meta["line_end"] - 1]
        ]


def test_missing_or_misaligned_transcript_does_not_invent_attribution():
    text = "Monday\nRae: Hi\nAri: Hello"
    assert (
        source_chunks(text)
        == source_chunks(text, {"date_time": "Monday", "dia_ids": ["x"]})
        == chunk_document(text)
    )


PASTED = """# Weekly sync

## 8 May 2023
Caroline: I went to a support group yesterday and it was powerful.
Melanie: That's great! What happened there?
Caroline: People shared their stories. I felt very supported.
Melanie: I'm reading Charlotte's Web to my kids this week.

## 25 May 2023
Melanie: I ran a charity race for mental health last Saturday.
Caroline: That's awesome, Mel! How long was it?
Melanie: It was a 5K and I finished in under thirty minutes.
"""


def test_pasted_transcript_is_detected_without_metadata():
    chunks = source_chunks(PASTED)

    assert [chunk.metadata["session_date_time"] for chunk in chunks] == [
        "8 May 2023",
        "25 May 2023",
    ]
    first, second = chunks
    assert first.text.splitlines()[0] == "8 May 2023"
    assert "yesterday (7 May 2023)" in first.text
    assert "last Saturday (20 May 2023)" in second.text
    assert first.metadata["speakers"] == ["Caroline", "Melanie"]
    # Turn ids and citations point at the uploaded document's own lines.
    lines = PASTED.splitlines()
    assert first.metadata["dia_ids"] == ["L4", "L5", "L6", "L7"]
    assert lines[first.line_start - 1].startswith("Caroline: I went")
    assert lines[second.line_end - 1].startswith("Melanie: It was a 5K")


def test_config_and_prose_with_labels_stay_documents():
    config = """Release 2023-05-08
Name: Payments Gateway
Owner: Platform Team
Region: Frankfurt Central
Tier: Gold Critical
"""
    prose = """Launch notes, 8 May 2023

The gateway moved to the new cluster after the April incident review.
Note: Rollbacks need a second approver from the platform team.
We kept the old cluster warm for a week before removing it.
Warning: The legacy endpoint stays read-only until June.
Most teams finished the migration within two days of the announcement.
"""
    changelog = """## 2023-05-08
Added: Export button on the reports page.
Fixed: Crash when the session expired during upload.
Added: Dark mode for the settings screen.
Fixed: Wrong totals in the monthly summary.
"""
    assert source_chunks(config) == chunk_document(config)
    assert source_chunks(prose) == chunk_document(prose)
    assert source_chunks(changelog) == chunk_document(changelog)


def test_detected_transcript_is_indexed_turn_by_turn(graph):
    service = IngestionService(graph, HCAGAdapter(graph))
    project = service.create_project("Pasted notes")
    service.ingest_item(project, "document", "Weekly sync", PASTED)

    chunks = graph.list_nodes(project, "KnowledgeChunk")
    metas = [json.loads(chunk["metadata_json"]) for chunk in chunks]
    assert sorted(meta["session_date_time"] for meta in metas) == ["25 May 2023", "8 May 2023"]
    assert all(meta["dia_ids"] for meta in metas)


def test_session_tail_retains_exchange_within_one_bounded_window():
    stamp = "2025-07-13"
    turns = [f"{name}: Record {i} " + "detail " * 48 for i, name in enumerate(["Ali", "Max"] * 5)]
    ids = [f"note-{i}" for i in range(len(turns))]
    chunks = source_chunks("\n".join([stamp, *turns]), {"date_time": stamp, "dia_ids": ids})
    assert len(chunks) == 2
    last = chunks[-1]
    assert last.token_count <= 480
    assert last.line_start < chunks[0].line_end - 1
    assert last.text.splitlines() == [stamp, *(t.strip() for t in turns[last.line_start - 2 :])]
    assert last.metadata["dia_ids"] == ids[last.line_start - 2 :]
    assert last.line_end == len(turns) + 1


def test_tail_context_does_not_cross_session_boundary():
    sessions = [
        "\n".join(
            [stamp, *(f"{speaker}: {word} " + "detail " * 50 for speaker in ["Ali", "Max"] * 5)]
        )
        for stamp, word in (("2025-07-13", "old"), ("2025-07-16", "new"))
    ]
    chunks = source_chunks("\n".join(sessions))
    assert len(chunks) == 4
    assert all("old" not in c.text and c.line_start >= 13 for c in chunks[2:])
    assert chunks[-1].metadata["dia_ids"][-1] == "L22"
