from __future__ import annotations

import hashlib
import re

from audiobook.domain.models import NarrationManuscript, SpeechChunk

SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9“‘])")


def _split_oversized(text: str, max_characters: int) -> list[str]:
    pieces = []
    remainder = text.strip()
    while len(remainder) > max_characters:
        position = remainder.rfind(" ", 0, max_characters + 1)
        if position < max_characters // 2:
            position = max_characters
        pieces.append(remainder[:position].strip())
        remainder = remainder[position:].strip()
    if remainder:
        pieces.append(remainder)
    return pieces


def plan_chunks(
    manuscript: NarrationManuscript,
    *,
    provider: str,
    voice: str,
    max_characters: int = 1_800,
) -> tuple[SpeechChunk, ...]:
    if max_characters < 100:
        raise ValueError("max_characters must be at least 100")
    units: list[tuple[str, str]] = []
    for entry in manuscript.entries:
        sentences = SENTENCE_BOUNDARY.split(entry.text.strip())
        for sentence in sentences:
            for piece in _split_oversized(sentence, max_characters):
                units.append((entry.id, piece))

    groups: list[tuple[list[str], list[str]]] = []
    current_ids: list[str] = []
    current_text: list[str] = []
    for entry_id, sentence in units:
        candidate = " ".join([*current_text, sentence])
        if current_text and len(candidate) > max_characters:
            groups.append((current_ids, current_text))
            current_ids, current_text = [], []
        if entry_id not in current_ids:
            current_ids.append(entry_id)
        current_text.append(sentence)
    if current_text:
        groups.append((current_ids, current_text))

    chunks = []
    for ordinal, (entry_ids, text_parts) in enumerate(groups):
        text = " ".join(text_parts)
        text_hash = hashlib.sha256(text.encode()).hexdigest()
        identity = hashlib.sha256(
            f"{manuscript.id}:{ordinal}:{provider}:{voice}:{text_hash}".encode()
        ).hexdigest()[:20]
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
