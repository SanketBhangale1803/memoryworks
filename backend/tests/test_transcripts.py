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


def test_missing_or_misaligned_transcript_does_not_invent_attribution():
    text = "Monday\nRae: Hi\nAri: Hello"
    assert (
        source_chunks(text)
        == source_chunks(text, {"date_time": "Monday", "dia_ids": ["x"]})
        == chunk_document(text)
    )
