"""Admission gate for ingested sources (docs/ARCHITECTURE.md, "HCAG activation").

Every connector funnels through ``IngestionService.ingest_item``, so this is the
single place that keeps a workspace from filling with things that are not text,
one enormous source, or more chunks than the workspace may hold.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app.core.config import settings

from .extractors import DocumentChunk, chunk_document
from .transcripts import source_chunks

Action = Literal["accept", "trim", "reject"]

# Only the start of a source is inspected: that is enough to tell text from
# binary, and a multi-megabyte source should not be scanned twice.
_INSPECT_CHARS = 100_000
# Above this share of replacement or control characters the content is binary.
MAX_BINARY_CHAR_SHARE = 0.02
_ALLOWED_CONTROLS = frozenset("\t\n\r\f")

# Magic prefixes of images, archives, and binary documents. Content is a str,
# so these are the same byte values read as latin-1 text. A file decoded with
# errors="replace" no longer matches them; the replacement share catches it.
_BINARY_MAGIC: tuple[tuple[str, str], ...] = (
    ("\xff\xd8\xff", "a JPEG image"),
    ("\x89PNG\r\n\x1a\n", "a PNG image"),
    ("GIF87a", "a GIF image"),
    ("GIF89a", "a GIF image"),
    ("PK\x03\x04", "a ZIP archive"),
    ("%PDF-", "a binary PDF"),
)

_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")


@dataclass(frozen=True)
class Decision:
    """What the gate allows for one source.

    ``content`` is the text to ingest: the source itself on accept, the
    outline-and-opening excerpt on trim, and empty on reject.
    """

    action: Action
    reason: str
    max_chunks: int
    content: str = ""
    partially_indexed: bool = False


def admit(
    source_type: str,
    title: str,
    content: str,
    *,
    existing_chunks_in_workspace: int = 0,
    transcript: dict | None = None,
) -> Decision:
    """Decide whether one source may enter the workspace's memory."""
    label = title.strip() or source_type or "This source"
    binary = _binary_reason(content)
    if binary:
        return Decision(
            "reject",
            f"{label} is not text: it looks like {binary}. MemoryWorks indexes text only.",
            0,
        )
    chunks = source_chunks(content, transcript)
    cap = max(0, int(settings.max_chunks_per_source))
    quota = max(0, int(settings.workspace_chunk_quota))
    planned = min(len(chunks), cap) if cap else len(chunks)
    if quota and existing_chunks_in_workspace + planned > quota:
        return Decision(
            "reject",
            f"The workspace chunk quota ({quota:,}) is full: {existing_chunks_in_workspace:,} "
            f"chunks are stored and {label} needs {planned:,} more. Delete sources or raise "
            "WORKSPACE_CHUNK_QUOTA.",
            0,
        )
    if cap and len(chunks) > cap:
        if chunks[0].metadata.get("dia_ids"):
            return Decision(
                "trim",
                f"{label} exceeds the {cap:,}-chunk cap. Indexed complete turns only.",
                cap,
                content="\n".join(content.splitlines()[: chunks[cap - 1].line_end]),
                partially_indexed=True,
            )
        return Decision(
            "trim",
            f"{label} is {len(chunks):,} chunks, beyond the {cap:,}-chunk source cap; only "
            "its heading outline and opening are indexed.",
            cap,
            content=_trim_to_cap(content, chunks, cap),
            partially_indexed=True,
        )
    return Decision("accept", "", len(chunks), content=content)


def _binary_reason(content: str) -> str:
    for magic, label in _BINARY_MAGIC:
        if content.startswith(magic):
            return label
    if len(content) >= 12 and content[4:8] == "ftyp":
        return "a video or audio container"
    sample = content[:_INSPECT_CHARS]
    if not sample:
        return ""
    replacements = sample.count("\ufffd")
    if replacements / len(sample) > MAX_BINARY_CHAR_SHARE:
        return f"{replacements * 100 / len(sample):.0f}% undecodable bytes"
    controls = sum(1 for char in sample if _is_control(char))
    if controls / len(sample) > MAX_BINARY_CHAR_SHARE:
        return f"{controls * 100 / len(sample):.0f}% control characters"
    return ""


def _is_control(char: str) -> bool:
    code = ord(char)
    return (code < 32 or 0x7F <= code <= 0x9F) and char not in _ALLOWED_CONTROLS


def _trim_to_cap(content: str, chunks: list[DocumentChunk], cap: int) -> str:
    """The opening chunks plus every later heading, kept within ``cap`` chunks."""
    lines = content.splitlines()
    keep = max(1, cap // 2)
    while keep >= 1:
        cutoff = chunks[min(keep, len(chunks)) - 1].line_end
        outline = [line for line in lines[cutoff:] if _HEADING_RE.match(line.strip())]
        parts = list(lines[:cutoff])
        if outline:
            parts.extend(["", "## Outline", *outline])
        candidate = "\n".join(parts).strip()
        if len(chunk_document(candidate)) <= cap:
            return candidate
        keep //= 2
    return "\n".join(lines[: chunks[0].line_end]).strip()
