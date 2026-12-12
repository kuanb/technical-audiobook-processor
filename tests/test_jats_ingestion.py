from __future__ import annotations

from audiobook.domain.models import FigureBlock, ParagraphBlock, PseudocodeBlock, TableBlock
from audiobook.ingestion.jats import ingest_jats


def test_jats_preserves_section_figure_tables_and_equation(jats_path):
    publication = ingest_jats(jats_path)

    assert publication.id == "journal.pone.0362515"
    assert publication.metadata.authors == ("Xiangyue Wang",)
    section = publication.section("sec008")
    assert section.title == "3.2. Path flexibility"
    assert any(
        isinstance(block, FigureBlock)
        and block.label == "Fig 3"
        and block.original_identifier == "pone.0362515.g003"
        for block in section.blocks
    )
    assert any(
        isinstance(block, TableBlock) and block.original_identifier == "pone.0362515.t001"
        for block in section.blocks
    )
    assert any(
        isinstance(block, PseudocodeBlock) and block.original_identifier == "pone.0362515.t002"
        for block in section.blocks
    )
    paragraph = next(block for block in section.blocks if isinstance(block, ParagraphBlock))
    assert paragraph.text.startswith("Path flexibility preserves prose")
    assert paragraph.inline_equations[0].id == "eq1"
    assert paragraph.inline_equations[0].mathml
    assert paragraph.references[0].target_id == "pone.0362515.g003"


def test_versioned_round_trip_is_lossless(jats_path):
    publication = ingest_jats(jats_path)
    restored = publication.from_versioned_json(publication.to_versioned_json())
    assert restored == publication
    assert restored.sections[0].blocks == publication.sections[0].blocks
