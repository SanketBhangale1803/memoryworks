"""Limits that keep a single document upload from exhausting API memory."""

from __future__ import annotations

import io
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.auth.app_auth import create_workspace
from app.ingestion import documents
from app.ingestion.documents import UnsupportedDocumentError, extract_document
from app.main import app

_PPTX_CONTENT_TYPES = (
    '<?xml version="1.0"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/ppt/presentation.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
    "</Types>"
)


def _build_pptx(slides: list[list[str]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", _PPTX_CONTENT_TYPES)
        for index, lines in enumerate(slides, start=1):
            paragraphs = "".join(
                f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" "<a:p><a:r><a:t>filler</a:t></a:r></a:p>"
                for line in lines
            )
            archive.writestr(
                f"ppt/slides/slide{index}.xml",
                '<?xml version="1.0"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:txBody>{paragraphs}</p:txBody></p:sld>",
            )
    return buffer.getvalue()


def _build_docx(text: str) -> bytes:
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def _build_pptx_bomb(slide_count: int = 4, slide_bytes: int = 60 * 1024 * 1024) -> bytes:
    """A small archive whose slides each expand to ~60MB of repetitive XML."""
    head = (
        '<?xml version="1.0"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:txBody>'
    )
    paragraph = "<a:p><a:r><a:t>padding padding padding padding</a:t></a:r></a:p>"
    tail = "</p:txBody></p:sld>"
    repeats = max(1, (slide_bytes - len(head) - len(tail)) // len(paragraph))
    slide_xml = head + paragraph * repeats + tail
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _PPTX_CONTENT_TYPES)
        for index in range(1, slide_count + 1):
            archive.writestr(f"ppt/slides/slide{index}.xml", slide_xml)
    return buffer.getvalue()


def test_pptx_decompression_bomb_fails_fast_without_parsing(monkeypatch):
    data = _build_pptx_bomb()
    assert len(data) < 5 * 1024 * 1024, "bomb should stay small on disk"

    parse_calls = 0
    real_fromstring = documents.ElementTree.fromstring

    def counting_fromstring(text, *args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_fromstring(text, *args, **kwargs)

    monkeypatch.setattr(documents.ElementTree, "fromstring", counting_fromstring)
    started = time.monotonic()
    with pytest.raises(UnsupportedDocumentError, match="compression ratio"):
        extract_document("bomb.pptx", data)
    elapsed = time.monotonic() - started

    assert elapsed < 3, f"bomb extraction took {elapsed:.2f}s"
    assert parse_calls == 0, "the bomb must be rejected before any XML is parsed"


def test_cumulative_decompressed_budget_is_shared_across_entries(monkeypatch):
    # Each entry is well under the budget, but the second one would cross it.
    monkeypatch.setattr(documents, "MAX_TOTAL_UNCOMPRESSED_BYTES", 5_000)
    noisy = "".join(f"{index:04d}" for index in range(1_000))
    data = _build_pptx([[noisy], [noisy]])

    with pytest.raises(UnsupportedDocumentError, match="decompressed content"):
        extract_document("shared-budget.pptx", data)


def test_normal_small_pptx_and_docx_still_extract():
    pptx = extract_document(
        "review.pptx", _build_pptx([["Incident review", "payments"], ["Root cause"]])
    )
    assert pptx.format == "pptx"
    assert pptx.metadata["slide_count"] == 2
    assert "Incident review" in pptx.text

    docx = extract_document("runbook.docx", _build_docx("Page the SRE on-call first."))
    assert docx.format == "docx"
    assert "Page the SRE on-call first." in docx.text


def _workspace_and_project(client: TestClient) -> tuple[str, str]:
    login = client.post(
        "/api/auth/dev-login",
        json={"email": "document-limits@example.com", "display_name": "Limits"},
    )
    token = login.json()["token"]
    create_workspace("Document Limits Workspace", f"Bearer {token}")
    project = client.post(
        "/api/projects",
        json={"name": "Document limits"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    return token, project["id"]


def test_oversized_file_upload_returns_413(graph, monkeypatch):
    from app.api import routes

    monkeypatch.setattr(routes, "MAX_SOURCE_BYTES", 16)
    with TestClient(app) as client:
        token, project_id = _workspace_and_project(client)
        response = client.post(
            "/api/ingest/file",
            data={"project_id": project_id},
            files={"file": ("large.txt", b"x" * 64, "text/plain")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 413, response.text
        assert "100MB" in response.json()["detail"]
