from __future__ import annotations

from audiobook.domain.models import FigureBlock
from audiobook.editorial.manuscript import assemble_manuscript
from audiobook.ingestion.jats import ingest_jats
from audiobook.providers.contracts import (
    CostEstimate,
    EditorialRequest,
    EditorialResult,
    ProviderCapabilities,
    ProviderUsage,
)
from audiobook.providers.mock import MockEditorialProvider


class AlternateEditorialProvider:
    @property
    def capabilities(self):
        return ProviderCapabilities(
            provider_id="alternate", models=("fixture-v1",), supports_images=True, local=True
        )

    def estimate_cost(self, request: EditorialRequest):
        return CostEstimate(
            amount=0, estimated_units=len(request.source_text), unit_name="characters"
        )

    def describe(self, request: EditorialRequest):
        return EditorialResult(
            request_id=request.request_id,
            narration=f"Alternate narration for {request.source_label}.",
            evidence=(request.source_block_id,),
            provider_id="alternate",
            model_id="fixture-v1",
            usage=ProviderUsage(input_units=len(request.source_text)),
        )


def test_provider_is_injected_without_changing_pipeline(jats_path):
    publication = ingest_jats(jats_path)
    section = publication.section("sec008")
    figure = next(block for block in section.blocks if isinstance(block, FigureBlock))
    generic_figure = figure.model_copy(
        update={
            "id": "generic-figure",
            "original_identifier": "generic-figure",
            "label": "Figure X",
        }
    )
    generic_section = section.model_copy(
        update={
            "blocks": tuple(
                generic_figure if block.id == figure.id else block for block in section.blocks
            )
        }
    )
    publication = publication.model_copy(update={"sections": (generic_section,)})

    mock = assemble_manuscript(publication, "sec008", MockEditorialProvider())
    alternate = assemble_manuscript(publication, "sec008", AlternateEditorialProvider())

    mock_source = [entry.text for entry in mock.entries if entry.entry_type == "source_prose"]
    alternate_source = [
        entry.text for entry in alternate.entries if entry.entry_type == "source_prose"
    ]
    assert mock_source == alternate_source
    assert any("Alternate narration" in item.text for item in alternate.entries)
    assert all(
        replacement.provenance == "provider"
        for replacement in alternate.replacements
        if replacement.source_block_id == "generic-figure"
    )


def test_initial_demo_uses_manual_source_grounded_replacements(jats_path):
    publication = ingest_jats(jats_path)
    manuscript = assemble_manuscript(publication, "sec008", MockEditorialProvider())
    by_source = {item.source_block_id: item for item in manuscript.replacements}
    assert by_source["pone.0362515.g003"].provenance == "manual"
    assert by_source["pone.0362515.t001"].source_label == "Table 1"
    assert "twelve-step" in by_source["pone.0362515.t002"].text
