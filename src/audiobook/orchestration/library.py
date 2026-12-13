from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from audiobook.domain.models import Publication, Section
from audiobook.orchestration.book import BookExport, book_audio_path, export_book
from audiobook.orchestration.service import ApplicationService
from audiobook.orchestration.spending import MICROS_PER_USD
from audiobook.orchestration.store import StateStore
from audiobook.providers.google_tts import DEFAULT_VOICE


def narrated_sections(publication: Publication) -> tuple[Section, ...]:
    return tuple(
        section
        for section in publication.sections
        if any(block.kind not in {"heading", "citation"} for block in section.blocks)
    )


def cloud_speech(
    service: ApplicationService,
    workspace_limit: float,
    *,
    key: str | None = None,
    run_limit: float = 0,
) -> ApplicationService:
    configured_cap = service.config.workspace_budget_usd
    if configured_cap is not None:
        workspace_limit = min(configured_cap, workspace_limit)
    if run_limit:
        spent = service.speech_budget.summary()["total_micros"]
        new_total = Decimal(spent) / MICROS_PER_USD + Decimal(str(run_limit))
        workspace_limit = min(workspace_limit, float(new_total))
    config = replace(
        service.config,
        providers=replace(
            service.config.providers,
            speech="google",
            google_api_key=key,
            allow_paid_providers=bool(key),
            max_external_cost_usd=run_limit,
        ),
        voice=DEFAULT_VOICE,
        locale="en-US",
        speaking_rate=1.0,
        workspace_budget_usd=workspace_limit,
    )
    return ApplicationService(config)


def render_book(
    service: ApplicationService, publication_id: str, job_id: str, *, live: bool
) -> BookExport | None:
    store = service.store
    try:
        publication = service.load_publication(publication_id)
        sections = narrated_sections(publication)
        store.update_job(job_id, status="running", progress=0, message="Rendering the book")
        renders = []
        for number, section in enumerate(sections, start=1):
            store.update_job(
                job_id,
                status="running",
                progress=(number - 1) / (len(sections) + 1),
                message=f"Chapter {number} of {len(sections)} · {section.title}",
            )
            _, render_id = service.synthesize(publication_id, section.id, live=live)
            renders.append(render_id)
        store.update_job(job_id, progress=0.95, message="Packaging the chaptered M4B")
        result = export_book(
            store=store,
            publication=publication,
            directory=service.publication_directory(publication_id),
            render_ids=renders,
            allow_partial=False,
        )
        store.update_job(
            job_id,
            status="completed",
            progress=1,
            message="Audiobook ready",
            output_path=str(result.audio_path),
        )
        return result
    except Exception as exc:
        store.update_job(
            job_id, status="failed", error=str(exc), message="Audiobook render stopped"
        )
        return None


def _book_voices(manifest: dict, store: StateStore) -> list[dict]:
    if "voices" in manifest:
        return manifest["voices"]
    voices = set()
    for chapter in manifest["chapters"]:
        with suppress(KeyError):
            job = store.get_job(chapter["render_job_id"])
            if job["provider_id"] and job["voice_name"]:
                voices.add((job["provider_id"], job["voice_name"]))
    return [{"provider": provider, "voice": voice} for provider, voice in sorted(voices)]


def book_exports(directory: Path, store: StateStore) -> list[dict]:
    exports = []
    for file in (directory / "exports" / "books").glob("*/chapters.json"):
        try:
            manifest = json.loads(file.read_text())
            book_audio_path(file.parent, manifest)
            last = manifest["chapters"][-1]
            exports.append(
                {
                    "id": file.parent.name,
                    "title": manifest["title"],
                    "chapter_count": len(manifest["chapters"]),
                    "seconds": last["end_ms"] // 1_000,
                    "modified": file.stat().st_mtime,
                    "voices": _book_voices(manifest, store),
                }
            )
        except (AttributeError, OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    return sorted(exports, key=lambda item: item["modified"], reverse=True)
