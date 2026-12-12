"""Dated, line-addressable dialogue. Each source line after the date is one turn."""

from .extractors import DocumentChunk, _token_count, chunk_document
from .relative_dates import ground_dates, session_date


def source_chunks(content: str, transcript: dict | None = None) -> list[DocumentChunk]:
    """Opt in with transcript metadata containing date_time and ordered dia_ids.

    Parse only the source text, so indexing cannot reintroduce redacted utterances
    from a second copy in metadata. Fall back to documents on ambiguous input.
    """
    if not isinstance(transcript, dict):
        return chunk_document(content)
    lines = content.splitlines()
    ids = transcript.get("dia_ids")
    stamp = transcript.get("date_time")
    if not (
        stamp
        and lines
        and lines[0] == stamp
        and isinstance(ids, list)
        and len(ids) == len(lines) - 1
    ):
        return chunk_document(content)
    session = session_date(stamp)
    turns = []
    for line in lines[1:]:
        speaker, split, message = line.partition(":")
        if not split or not speaker.strip():
            return chunk_document(content)
        turns.append((speaker.strip(), ground_dates(message.strip(), session)))
    chunks = []
    for start in range(0, len(turns), 6):
        group = turns[start : start + 6]
        speakers = list(dict.fromkeys(speaker for speaker, _ in group))
        text = "\n".join([stamp, *(f"{speaker}: {message}" for speaker, message in group)])
        end = start + len(group)
        chunks.append(
            DocumentChunk(
                text=text,
                line_start=start + 2,
                line_end=end + 1,
                section=f"{stamp} · {', '.join(speakers)}",
                token_count=_token_count(text),
                metadata={
                    "dia_ids": ids[start:end],
                    "speakers": speakers,
                    "session_date_time": stamp,
                },
            )
        )
    return chunks
