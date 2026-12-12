from __future__ import annotations

from audiobook.domain.models import FigureBlock
from audiobook.editorial.manuscript import assemble_manuscript
from audiobook.ingestion.jats import ingest_jats
from audiobook.providers.contracts import (
    CostEstimate,
    EditorialDetail,
    EditorialRequest,
    EditorialResult,
    ProviderCapabilities,
    ProviderUsage,
)
from audiobook.providers.mock import MockEditorialProvider
from audiobook.providers.source import SourceEditorialProvider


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
    seeded = assemble_manuscript(publication, "sec008", SourceEditorialProvider())
    assert [entry.text for entry in seeded.entries] == [entry.text for entry in manuscript.entries]


def test_source_editorial_ranges_are_grounded_in_comparable_table_columns():
    provider = SourceEditorialProvider()
    request = EditorialRequest(
        request_id="table",
        source_block_id="table",
        source_label="Table 7",
        source_text="Estimates by vehicle class",
        source_kind="table",
        table_headers=(
            ("", "Effect", "Uncertainty", "Mixed units"),
            ("Class", "Estimate", "SE", ""),
        ),
        table_rows=(("Light", "−0.21", "3.5%", "10"), ("Heavy", "0.42", "4.4%", "25%")),
        policy_version="test",
    )
    balanced = provider.describe(request)
    assert balanced.narration == (
        "Table 7. Estimates by vehicle class. The source lists 2 data rows. "
        "Effect, Estimate ranges from negative 0.21 to 0.42."
    )
    assert (
        "Uncertainty, SE ranges from 3.5% to 4.4%."
        in provider.describe(
            request.model_copy(update={"detail": EditorialDetail.DETAILED})
        ).narration
    )
    concise = provider.describe(request.model_copy(update={"detail": EditorialDetail.CONCISE}))
    assert "ranges from" not in concise.narration
    ambiguous = request.model_copy(
        update={
            "table_headers": (("Class", "Estimate"),),
            "table_rows": (("Light", "−0.21"), ("Heavy", "4.4%")),
        }
    )
    assert "ranges from" not in provider.describe(ambiguous).narration


def test_source_editorial_keeps_uncertain_figures_and_equations_reviewable():
    provider = SourceEditorialProvider()
    caption = "Travel speed over time"
    figure = EditorialRequest(
        request_id="figure",
        source_block_id="fg",
        source_label="Figure 2",
        source_text=caption,
        source_kind="figure",
        policy_version="test",
    )
    described = provider.describe(figure)
    assert described.narration == f"Figure 2. {caption}."
    assert described.evidence == ("fg", caption)
    assert "axes" in described.uncertainty

    equation = EditorialRequest(
        request_id="equation",
        source_block_id="eq",
        source_label="(4)",
        source_text="δ1 = −1 / 2",
        source_kind="equation",
        mathml="""<math><mtable><mtr><mtd><msub><mi>δ</mi><mn>1</mn></msub><mi>⩾</mi>
        <mfrac><mrow><mo>−</mo><mn>1</mn></mrow><mn>2</mn></mfrac></mtd></mtr></mtable></math>""",
        policy_version="test",
    )
    assert provider.describe(equation).narration == (
        "Equation (4). delta sub 1 is greater than or equal to fraction with numerator minus 1 "
        "and denominator 2, end fraction."
    )
    unsupported = provider.describe(
        equation.model_copy(
            update={"mathml": "<math><mtable><mtr><mtd/><mtd/></mtr></mtable></math>"}
        )
    )
    assert unsupported.narration == "Equation (4). See the original in the companion guide."
    assert "reviewed" in unsupported.uncertainty
