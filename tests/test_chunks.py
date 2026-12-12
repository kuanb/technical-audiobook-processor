from __future__ import annotations

from audiobook.editorial import assemble_manuscript
from audiobook.ingestion.jats import ingest_jats
from audiobook.narration import plan_chunks
from audiobook.providers.mock import MockEditorialProvider


def test_chunk_plan_is_deterministic_and_covers_manuscript(jats_path):
    publication = ingest_jats(jats_path)
    manuscript = assemble_manuscript(publication, "sec008", MockEditorialProvider())
    first = plan_chunks(manuscript, provider="mock", voice="test", max_characters=180)
    second = plan_chunks(manuscript, provider="mock", voice="test", max_characters=180)

    assert first == second
    assert all(len(chunk.text) <= 180 for chunk in first)
    combined = " ".join(chunk.text for chunk in first)
    expected = " ".join(entry.text.strip() for entry in manuscript.entries)
    assert combined == expected
