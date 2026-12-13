from __future__ import annotations

import json
import math
import os
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import typer

from audiobook.config import AppConfig
from audiobook.domain.models import ParagraphBlock
from audiobook.orchestration import ApplicationService
from audiobook.orchestration.book import export_book
from audiobook.orchestration.spending import MICROS_PER_USD
from audiobook.packaging.anthology import AnthologyManifest, build_anthology_epub
from audiobook.packaging.audio import AudioPackagingError
from audiobook.providers.contracts import (
    EditorialDetail,
    ProviderError,
    SpeechProvider,
    SpeechRequest,
)
from audiobook.providers.google_tts import DEFAULT_VOICE, GoogleCloudSpeechProvider

app = typer.Typer(
    name="audiobook",
    help="Convert technical publications into source-faithful local audiobooks.",
    no_args_is_help=True,
)


def _service(workspace: Path | None = None) -> ApplicationService:
    return ApplicationService(AppConfig.from_env(workspace))


@app.command("build-anthology")
def build_anthology(
    manifest: Annotated[Path, typer.Argument(exists=True, dir_okay=False, resolve_path=True)],
    output: Annotated[Path, typer.Option("--output", dir_okay=False, resolve_path=True)],
) -> None:
    """Package reviewed multi-source narration and provenance into a local EPUB."""
    try:
        book = AnthologyManifest.model_validate_json(manifest.read_bytes())
        path = build_anthology_epub(book, output)
    except (OSError, ValueError) as exc:
        typer.echo(f"Anthology build failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(path)


@app.command("import")
def import_document(
    source: Annotated[Path, typer.Argument(exists=True, dir_okay=False, resolve_path=True)],
    pdf: Annotated[
        Path | None,
        typer.Option(
            "--pdf", exists=True, dir_okay=False, resolve_path=True, help="Visual PDF reference"
        ),
    ] = None,
    fetch_assets: Annotated[
        bool, typer.Option("--fetch-assets", help="Retain allowlisted PLOS visuals locally")
    ] = False,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Import JATS XML or EPUB into the persistent document IR."""
    publication = _service(workspace).import_publication(
        source, visual_reference=pdf, fetch_assets=fetch_assets
    )
    typer.echo(f"Imported {publication.id}: {publication.metadata.title}")
    typer.echo(f"{len(publication.sections)} sections; {len(publication.diagnostics)} diagnostics")


@app.command()
def inspect(
    publication_id: str,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the publication or selected section as JSON")
    ] = False,
    section: Annotated[
        str | None, typer.Option(help="Inspect one section and its saved manuscript")
    ] = None,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Inspect a persisted publication and its structured blocks."""
    service = _service(workspace)
    try:
        publication = service.load_publication(publication_id)
        selected = publication.section(section) if section else None
    except KeyError as exc:
        typer.echo(str(exc.args[0]), err=True)
        raise typer.Exit(1) from exc
    if as_json:
        typer.echo(
            selected.model_dump_json(indent=2) if selected else publication.to_versioned_json()
        )
        return
    typer.echo(publication.metadata.title)
    typer.echo(", ".join(publication.metadata.authors))
    for item in (selected,) if selected else publication.sections:
        counts = Counter(block.kind for block in item.blocks)
        words = sum(
            len(block.text.split()) for block in item.blocks if isinstance(block, ParagraphBlock)
        )
        typer.echo(
            f"{item.id}  {item.title}  {words} prose words  {json.dumps(counts, sort_keys=True)}"
        )
    for diagnostic in publication.diagnostics:
        if (
            selected is None
            or diagnostic.source is None
            or diagnostic.source.section_id == selected.id
        ):
            typer.echo(f"[{diagnostic.severity}] {diagnostic.code}: {diagnostic.message}")
    if selected is None:
        return
    manuscript = service.load_manuscript(publication.id, selected.id)
    if manuscript is None:
        typer.echo("No saved manuscript. Run audiobook prepare for this section.")
        return
    typer.echo(
        f"\nSaved manuscript {service.manuscript_path(publication.id, selected.id).with_suffix('.txt')}"
    )
    typer.echo(manuscript.text)
    try:
        plan = service.plan_synthesis(publication.id, selected.id)
    except (ProviderError, ValueError) as exc:
        typer.echo(f"Speech estimate unavailable. {exc}", err=True)
        return
    provider = service.providers.speech.capabilities.provider_id
    typer.echo(
        f"\n{provider} · {plan.characters_to_synthesize} uncached characters · "
        f"estimated list-price cost ${plan.estimated_cost_usd:.5f} USD"
    )


@app.command()
def prepare(
    publication_id: str,
    section: Annotated[str, typer.Option("--section")] = "sec008",
    detail: Annotated[
        EditorialDetail, typer.Option(help="Level of detail for automatic descriptions")
    ] = EditorialDetail.BALANCED,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Create an editable narration manuscript without paid requests."""
    manuscript, job_id = _service(workspace).prepare(publication_id, section, detail=detail)
    typer.echo(f"Prepared {len(manuscript.entries)} entries ({job_id})")


@app.command()
def synthesize(
    publication_id: str,
    section: Annotated[str, typer.Option("--section")] = "sec008",
    provider: Annotated[str | None, typer.Option(help="Speech provider to use")] = None,
    voice: Annotated[str | None, typer.Option(help="Voice name for the selected provider")] = None,
    locale: Annotated[str | None, typer.Option(help="Speech language and region")] = None,
    rate: Annotated[float | None, typer.Option(min=0.25, max=4.0)] = None,
    dry_run: Annotated[
        bool, typer.Option(help="Estimate missing clips without synthesizing")
    ] = False,
    live: Annotated[
        bool, typer.Option(help="Explicitly authorize external speech synthesis")
    ] = False,
    max_cost_usd: Annotated[
        float | None, typer.Option(min=0, help="Maximum estimated external cost for this run")
    ] = None,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Plan a section or render it into an MP3."""
    if dry_run and live:
        raise typer.BadParameter("Choose either --dry-run or --live")
    if max_cost_usd is not None and not math.isfinite(max_cost_usd):
        raise typer.BadParameter("Use a finite cost limit", param_hint="--max-cost-usd")
    if live and (max_cost_usd is None or max_cost_usd <= 0):
        raise typer.BadParameter("Live synthesis requires a positive --max-cost-usd")

    try:
        config = AppConfig.from_env(workspace)
        provider_name = provider or config.providers.speech
        configured_voice = config.voice
        if provider_name != config.providers.speech:
            configured_voice = DEFAULT_VOICE if provider_name == "google" else "Samantha"
        config = replace(
            config,
            providers=replace(
                config.providers,
                speech=provider_name,
                allow_paid_providers=config.providers.allow_paid_providers or live,
                max_external_cost_usd=(
                    max_cost_usd
                    if max_cost_usd is not None
                    else config.providers.max_external_cost_usd
                ),
            ),
            voice=voice or configured_voice,
            locale=locale or config.locale,
            speaking_rate=rate if rate is not None else config.speaking_rate,
        )
        service = ApplicationService(config)
        capabilities = service.providers.speech.capabilities
        if dry_run or (not capabilities.local and not live):
            plan = service.plan_synthesis(publication_id, section)
            cached = sum(clip.cached for clip in plan.clips)
            typer.echo(
                f"{provider_name} · {config.voice} · {config.locale}, {config.speaking_rate:g}×"
            )
            typer.echo(
                f"{len(plan.clips)} chunks ({cached} cached), {plan.characters_to_synthesize} characters to synthesize"
            )
            typer.echo(f"Estimated list-price cost: ${plan.estimated_cost_usd:.5f} USD")
            typer.echo("Dry run. The estimate was calculated locally.")
            return
        if provider_name == "google" and not os.getenv("GOOGLE_CLOUD_QUOTA_PROJECT"):
            raise ValueError("Set GOOGLE_CLOUD_QUOTA_PROJECT to the approved Google Cloud project")
        output, job_id = service.synthesize(publication_id, section, live=live)
    except (ProviderError, ValueError, KeyError) as exc:
        typer.echo(f"Synthesis failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Created {output} ({job_id})")


@app.command("export")
def export_audiobook(
    publication_id: str,
    render: Annotated[
        list[str],
        typer.Option("--render", help="Completed speech job ID. Repeat for each chapter."),
    ],
    partial: Annotated[
        bool, typer.Option(help="Allow a clearly labeled subset of the publication")
    ] = False,
    cover: Annotated[
        Path | None, typer.Option(exists=True, dir_okay=False, help="Optional PNG or JPEG")
    ] = None,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Package completed speech clips into a chaptered M4B and offline visual guide."""
    try:
        service = _service(workspace)
        publication = service.load_publication(publication_id)
        result = export_book(
            store=service.store,
            publication=publication,
            directory=service.publication_directory(publication.id),
            render_ids=render,
            allow_partial=partial,
            cover=cover,
        )
    except (AudioPackagingError, KeyError, ValueError, OSError) as exc:
        typer.echo(f"Export failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(
        f"Created {'partial ' if result.partial else ''}M4B with {result.chapter_count} chapter(s)"
    )
    typer.echo(result.audio_path)
    typer.echo(result.manifest_path)
    typer.echo(result.guide_path)


@app.command("preview-voice")
def preview_voice(
    publication_id: str,
    section: Annotated[str, typer.Option("--section")] = "sec008",
    entry: Annotated[int, typer.Option(min=1, help="Manuscript entry number, starting at 1")] = 1,
    voice: Annotated[
        str, typer.Option(help="Full Google Cloud Chirp 3 HD voice name")
    ] = DEFAULT_VOICE,
    locale: Annotated[str, typer.Option(help="Voice locale")] = "en-US",
    rate: Annotated[float, typer.Option(min=0.25, max=4.0)] = 1.0,
    live: Annotated[bool, typer.Option(help="Send the selected entry to Google Cloud TTS")] = False,
    max_cost_usd: Annotated[
        float, typer.Option(min=0, help="Explicit USD limit for this one preview")
    ] = 0.0,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Estimate a Google Cloud voice preview. Rendering requires explicit opt-in."""
    if not math.isfinite(max_cost_usd):
        raise typer.BadParameter("Use a finite cost limit", param_hint="--max-cost-usd")
    if not math.isfinite(rate):
        raise typer.BadParameter("Use a finite speaking rate", param_hint="--rate")
    service = _service(workspace)
    try:
        publication = service.load_publication(publication_id)
        selected_section = publication.section(section)
    except KeyError as exc:
        raise typer.BadParameter(
            f"Unknown publication or section: {publication_id}/{section}"
        ) from exc
    manuscript = service.load_manuscript(publication.id, selected_section.id)
    if manuscript is None or entry > len(manuscript.entries):
        raise typer.BadParameter("Choose an entry from a prepared manuscript", param_hint="--entry")

    selected = manuscript.entries[entry - 1]
    preview_id = f"chirp3-{uuid4().hex[:12]}"
    request = SpeechRequest(
        request_id=preview_id,
        text=selected.text,
        output_path=service.config.workspace / "voice-previews" / f"{preview_id}.wav",
        voice=voice,
        locale=locale,
        speaking_rate=rate,
    )
    provider: SpeechProvider = GoogleCloudSpeechProvider()
    try:
        estimate = provider.estimate_cost(request)
        typer.echo(f"{selected_section.title}, entry {entry} ({selected.id})")
        typer.echo(
            f"{request.voice} at {request.speaking_rate:g}×, {estimate.estimated_units} characters"
        )
        typer.echo(f"Estimated list-price cost: ${estimate.amount:.5f} USD")
        if not live:
            typer.echo("Dry run. The estimate was calculated locally.")
            return
        if max_cost_usd <= 0 or estimate.amount > max_cost_usd:
            raise typer.BadParameter(
                "Set an explicit positive limit that covers the estimate",
                param_hint="--max-cost-usd",
            )
        with service.speech_budget.reserve(
            provider.capabilities.provider_id, {request.request_id: estimate.amount}, max_cost_usd
        ) as reservation:
            result = reservation.synthesize(provider, request)
    except (ProviderError, ValueError) as exc:
        typer.echo(f"Voice preview failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Created {result.audio_path} ({result.duration_seconds:.1f}s)")
    typer.echo("Google Cloud billing supplies the actual cost.")


@app.command()
def spending(
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Inspect this workspace's recorded paid speech requests."""
    budget = _service(workspace).speech_budget
    summary = budget.summary()
    typer.echo(f"Workspace paid speech total: ${summary['total_micros'] / MICROS_PER_USD:.6f} USD")
    if budget.workspace_limit is not None:
        typer.echo(f"Workspace limit: ${budget.workspace_limit / MICROS_PER_USD:.6f} USD")
    typer.echo(
        f"{summary['reserved']} reserved, {summary['unconfirmed']} unconfirmed, "
        f"{summary['estimated']} completed at estimated cost, "
        f"{summary['reconciled']} completed at reported cost"
    )


@app.command()
def serve(
    host: Annotated[
        str, typer.Option(help="Bind address; localhost is the safe default")
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="HTTP port")] = 8765,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Launch the desktop-style local web application."""
    if host not in {"127.0.0.1", "localhost", "::1"}:
        typer.echo(
            "Warning: binding beyond localhost exposes local publication artifacts.", err=True
        )
    import uvicorn

    from audiobook.web import create_app

    uvicorn.run(create_app(_service(workspace)), host=host, port=port)
