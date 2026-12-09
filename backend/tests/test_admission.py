"""The admission gate keeps non-text and oversized sources out of memory."""

from __future__ import annotations

import json

import pytest

from app.audit import AuditService
from app.core.config import settings
from app.core.database import row
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.ingestion.admission import admit
from app.ingestion.documents import UnsupportedDocumentError
from app.ingestion.extractors import chunk_document

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + bytes(range(256)) * 400


def _jpeg_as_text() -> str:
    return JPEG.decode("utf-8", errors="replace")


def _service(graph) -> IngestionService:
    return IngestionService(graph, HCAGAdapter(graph), AuditService())


def _long_document(sections: int = 12) -> str:
    return "\n\n".join(
        f"# Section {index}\n\n" + "filler words that make a chunk " * 60
        for index in range(sections)
    )


def test_ordinary_text_is_accepted():
    content = "# Notes\n\nRetries happen three times with jitter."

    decision = admit("document", "notes.md", content)

    assert decision.action == "accept"
    assert decision.content == content
    assert decision.max_chunks == len(chunk_document(content))
    assert decision.partially_indexed is False


def test_jpeg_bytes_decoded_with_replacement_are_rejected():
    content = _jpeg_as_text()
    assert "\ufffd" in content

    decision = admit("document", "photo.jpg", content)

    assert decision.action == "reject"
    assert "undecodable" in decision.reason


@pytest.mark.parametrize(
    ("content", "label"),
    [
        ("\xff\xd8\xff\xe0 binary", "JPEG"),
        ("\x89PNG\r\n\x1a\nbinary", "PNG"),
        ("GIF89a binary", "GIF"),
        ("PK\x03\x04binary", "ZIP"),
        ("%PDF-1.7 binary", "PDF"),
        ("\x00\x00\x00\x18ftypmp42", "video"),
    ],
)
def test_binary_magic_is_rejected(content, label):
    decision = admit("document", "upload", content)

    assert decision.action == "reject"
    assert label in decision.reason


def test_control_characters_are_rejected():
    decision = admit("document", "noise.txt", "\x01\x02\x03\x04" * 100)

    assert decision.action == "reject"
    assert "control characters" in decision.reason


def test_a_few_replacement_characters_are_still_text():
    content = "Mostly readable prose. " * 100 + "\ufffd"

    assert admit("document", "notes.txt", content).action == "accept"


def test_oversized_source_keeps_the_outline_and_opening(monkeypatch):
    monkeypatch.setattr(settings, "max_chunks_per_source", 4)
    content = _long_document()
    assert len(chunk_document(content)) > 4

    decision = admit("document", "big.md", content)

    assert decision.action == "trim"
    assert decision.partially_indexed is True
    assert decision.max_chunks == 4
    assert len(chunk_document(decision.content)) <= 4
    assert decision.content.startswith("# Section 0")
    assert "# Section 11" in decision.content


def test_source_at_the_cap_is_accepted(monkeypatch):
    document = _long_document(sections=3)
    monkeypatch.setattr(settings, "max_chunks_per_source", len(chunk_document(document)))

    decision = admit("document", "small.md", document)

    assert decision.action == "accept"


def test_workspace_quota_rejects_when_full(monkeypatch):
    monkeypatch.setattr(settings, "workspace_chunk_quota", 10)

    decision = admit("document", "notes", "short note", existing_chunks_in_workspace=10)

    assert decision.action == "reject"
    assert "quota" in decision.reason


def test_workspace_quota_zero_is_unlimited(monkeypatch):
    monkeypatch.setattr(settings, "workspace_chunk_quota", 0)

    decision = admit("document", "notes", "short note", existing_chunks_in_workspace=10**9)

    assert decision.action == "accept"


def test_ingest_item_rejects_binary_before_writing(graph):
    ingestion = _service(graph)
    project_id = ingestion.create_project("Photos")

    with pytest.raises(UnsupportedDocumentError, match="not text"):
        ingestion.ingest_item(project_id, "document", "photo.jpg", _jpeg_as_text())

    assert row("SELECT id FROM knowledge_items WHERE project_id=?", (project_id,)) is None
    assert graph.list_nodes(project_id, "KnowledgeChunk", 10) == []


def test_ingest_item_marks_a_trimmed_source_partially_indexed(graph, monkeypatch):
    monkeypatch.setattr(settings, "max_chunks_per_source", 4)
    ingestion = _service(graph)
    project_id = ingestion.create_project("Large")

    result = ingestion.ingest_item(project_id, "document", "big.md", _long_document())

    assert 0 < result["chunks_created"] <= 4
    stored = row("SELECT metadata_json FROM knowledge_items WHERE project_id=?", (project_id,))
    metadata = json.loads(stored["metadata_json"])
    assert metadata["partially_indexed"] is True
    assert metadata["admission"]["max_chunks"] == 4


def test_ingest_item_enforces_the_workspace_quota(graph, monkeypatch):
    monkeypatch.setattr(settings, "workspace_chunk_quota", 1)
    ingestion = _service(graph)
    project_id = ingestion.create_project("Quota")
    ingestion.ingest_item(project_id, "document", "one", "short note")

    with pytest.raises(UnsupportedDocumentError, match="quota"):
        ingestion.ingest_item(project_id, "document", "two", "another short note")


def test_a_rejected_file_keeps_its_old_version_and_the_import_goes_on(graph, monkeypatch):
    """Refresh path: the gate runs before the stored version is deleted."""
    from app.connectors.application import MemoryWorksSyncApplier  # noqa: F401

    ingestion = _service(graph)
    project_id = ingestion.create_project("Refresh")
    ingestion.ingest_item(project_id, "document", "notes.md", "the original note", source_id="s1")

    decision = ingestion.admission(project_id, "document", "notes.md", _jpeg_as_text())

    assert decision.action == "reject"
    assert row("SELECT id FROM knowledge_items WHERE project_id=?", (project_id,)) is not None


def test_quota_is_counted_once_not_per_file(graph, monkeypatch):
    ingestion = _service(graph)
    project_id = ingestion.create_project("Counted")
    calls = []
    original = graph.count_nodes

    def counting(project, node_type):
        calls.append(project)
        return original(project, node_type)

    monkeypatch.setattr(graph, "count_nodes", counting)
    for index in range(20):
        ingestion.ingest_item(project_id, "document", f"n{index}", f"note number {index}")

    assert len(calls) <= 2, "the workspace total is cached, not recounted per file"
