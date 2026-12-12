from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from audiobook.config import AppConfig
from audiobook.orchestration import ApplicationService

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
