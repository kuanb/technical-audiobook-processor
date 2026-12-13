from __future__ import annotations

from audiobook.editorial import assemble_manuscript
from audiobook.ingestion.jats import ingest_jats
from audiobook.narration import plan_chunks
from audiobook.providers.google_tts import GoogleCloudSpeechProvider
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


def test_chirp_plan_splits_long_sentences_across_requests_without_rewriting(jats_path):
    publication = ingest_jats(jats_path)
    manuscript = assemble_manuscript(publication, "sec008", MockEditorialProvider())
    sentence = " ".join(["Repeated café wording"] * 45) + "."
    manuscript.entries = manuscript.entries[:1]
    manuscript.entries[0].text = f"A short opening sentence. {sentence} A short ending sentence."
    capabilities = GoogleCloudSpeechProvider().capabilities
    chunks = plan_chunks(
        manuscript,
        provider="google",
        voice="test",
        max_bytes=capabilities.max_input_bytes,
        max_sentence_bytes=capabilities.max_sentence_bytes,
    )
    assert chunks[0].text == "A short opening sentence."
    assert chunks[-1].text == "A short ending sentence."
    assert len(chunks) >= 5
    assert all(len(chunk.text.encode()) <= capabilities.max_sentence_bytes for chunk in chunks)
    assert " ".join(chunk.text for chunk in chunks) == manuscript.entries[0].text
