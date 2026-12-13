from __future__ import annotations

import hashlib
import re

from audiobook.domain.models import NarrationManuscript, SpeechChunk

SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9“‘])")


def _prefix_under_limit(text: str, max_characters: int, max_bytes: int | None) -> str:
    prefix = text[:max_characters]
    if max_bytes is not None:
        prefix = prefix.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return prefix


def _split_oversized(text: str, max_characters: int, max_bytes: int | None) -> list[str]:
    pieces = []
    remainder = text.strip()
    while remainder:
        prefix = _prefix_under_limit(remainder, max_characters, max_bytes)
        if prefix == remainder:
            pieces.append(remainder)
            break
        limit = len(prefix)
        position = remainder.rfind(" ", 0, limit + 1)
        if position <= 0 or position < limit // 2:
            position = limit
        pieces.append(remainder[:position].strip())
        remainder = remainder[position:].strip()
    return pieces


def plan_chunks(
    manuscript: NarrationManuscript,
    *,
    provider: str,
    voice: str,
    max_characters: int = 1_800,
    max_bytes: int | None = None,
    max_sentence_bytes: int | None = None,
    cache_variant: str = "",
) -> tuple[SpeechChunk, ...]:
    if max_characters < 100:
        raise ValueError("max_characters must be at least 100")
    if max_bytes is not None and max_bytes < 4:
        raise ValueError("max_bytes must fit at least one UTF-8 code point")
    if max_sentence_bytes is not None and max_sentence_bytes < 4:
        raise ValueError("max_sentence_bytes must fit at least one UTF-8 code point")
    sentence_bytes = (
        min(max_bytes or max_sentence_bytes, max_sentence_bytes)
        if max_sentence_bytes
        else max_bytes
    )
    units: list[tuple[str, str, bool]] = []
    for entry in manuscript.entries:
        sentences = SENTENCE_BOUNDARY.split(entry.text.strip())
        for sentence in sentences:
            parts = _split_oversized(sentence, max_characters, sentence_bytes)
            for piece in parts:
                units.append((entry.id, piece, max_sentence_bytes is not None and len(parts) > 1))

    groups: list[tuple[list[str], list[str]]] = []
    current_ids: list[str] = []
    current_text: list[str] = []
    for entry_id, sentence, standalone in units:
        candidate = " ".join([*current_text, sentence])
        # A join across paragraphs without punctuation can turn two short lines
        # into a single sentence for the speech provider.
        unfinished = (
            max_sentence_bytes is not None
            and current_text
            and not current_text[-1].endswith((".", "!", "?"))
        )
        if current_text and (
            standalone
            or unfinished
            or _prefix_under_limit(candidate, max_characters, max_bytes) != candidate
        ):
            groups.append((current_ids, current_text))
            current_ids, current_text = [], []
        if standalone:
            groups.append(([entry_id], [sentence]))
            continue
        if entry_id not in current_ids:
            current_ids.append(entry_id)
        current_text.append(sentence)
    if current_text:
        groups.append((current_ids, current_text))

    chunks = []
    for ordinal, (entry_ids, text_parts) in enumerate(groups):
        text = " ".join(text_parts)
        text_hash = hashlib.sha256(text.encode()).hexdigest()
        cache_key = f"{manuscript.id}:{ordinal}:{provider}:{voice}:{text_hash}"
        if cache_variant:
            cache_key = f"{cache_key}:{cache_variant}"
        identity = hashlib.sha256(cache_key.encode()).hexdigest()[:20]
        chunks.append(
            SpeechChunk(
                id=f"chunk-{identity}",
                ordinal=ordinal,
                manuscript_id=manuscript.id,
                entry_ids=tuple(entry_ids),
                text=text,
                text_sha256=text_hash,
                provider=provider,
                voice=voice,
            )
        )
    return tuple(chunks)
