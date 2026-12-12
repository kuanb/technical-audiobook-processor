from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import typer

from audiobook.config import AppConfig
from audiobook.orchestration import ApplicationService
from audiobook.providers.contracts import ProviderError, SpeechProvider, SpeechRequest
from audiobook.providers.google_tts import DEFAULT_VOICE, GoogleCloudSpeechProvider

app = typer.Typer(
    name="audiobook",
    help="Convert technical publications into source-faithful local audiobooks.",
    no_args_is_help=True,
)


def _service(workspace: Path | None = None) -> ApplicationService:
    return ApplicationService(AppConfig.from_env(workspace))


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
    as_json: Annotated[bool, typer.Option("--json", help="Print full versioned IR")] = False,
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Inspect a persisted publication and its structured blocks."""
    publication = _service(workspace).load_publication(publication_id)
    if as_json:
        typer.echo(publication.to_versioned_json())
        return
    typer.echo(publication.metadata.title)
    typer.echo(", ".join(publication.metadata.authors))
    for section in publication.sections:
        counts: dict[str, int] = {}
        for block in section.blocks:
            counts[block.kind] = counts.get(block.kind, 0) + 1
        typer.echo(f"{section.id}  {section.title}  {json.dumps(counts, sort_keys=True)}")
    for diagnostic in publication.diagnostics:
        typer.echo(f"[{diagnostic.severity}] {diagnostic.code}: {diagnostic.message}")


@app.command()
def prepare(
    publication_id: str,
    section: Annotated[str, typer.Option("--section")] = "sec008",
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Create an editable narration manuscript without paid requests."""
    manuscript, job_id = _service(workspace).prepare(publication_id, section)
    typer.echo(f"Prepared {len(manuscript.entries)} entries ({job_id})")


@app.command()
def synthesize(
    publication_id: str,
    section: Annotated[str, typer.Option("--section")] = "sec008",
    workspace: Annotated[Path | None, typer.Option("--workspace")] = None,
) -> None:
    """Render cached local chunks and assemble an MP3 with FFmpeg."""
    output, job_id = _service(workspace).synthesize(publication_id, section)
    typer.echo(f"Created {output} ({job_id})")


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
        result = provider.synthesize(request)
    except ProviderError as exc:
        typer.echo(f"Voice preview failed ({exc.code}): {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Created {result.audio_path} ({result.duration_seconds:.1f}s)")
    typer.echo("Google Cloud billing supplies the actual cost.")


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
