from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from audiobook.domain.models import Publication, Section
from audiobook.domain.titles import clean_source_title
from audiobook.editorial.end_matter import terminal_section_ids
from audiobook.orchestration.book import BookExport, book_audio_path, export_book, matching_render
from audiobook.orchestration.service import ApplicationService
from audiobook.orchestration.speech import SectionBusy, section_render_lock
from audiobook.orchestration.spending import MICROS_PER_USD
from audiobook.orchestration.store import StateStore
from audiobook.packaging.audio import AudioPackagingError
from audiobook.packaging.formats import FORMATS, delivery_path, delivery_ready
from audiobook.providers.google_tts import DEFAULT_VOICE


def narrated_sections(publication: Publication) -> tuple[Section, ...]:
    end_matter = terminal_section_ids(publication.sections)
    return tuple(
        section
        for section in publication.sections
        if section.id not in end_matter
        and any(block.kind not in {"heading", "citation"} for block in section.blocks)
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


def recover_interrupted_books(service: ApplicationService) -> None:
    for job in service.store.list_jobs(limit=0):
        if job["stage"] != "book" or job["status"] not in {"queued", "running"}:
            continue
        directory = service.publication_directory(job["publication_id"]) / "exports" / "books"
        with suppress(SectionBusy), section_render_lock(directory):
            service.store.update_job(
                job["id"],
                if_status=("queued", "running"),
                status="failed",
                message="Audiobook generation interrupted",
                error="Choose the same voice and generate again to reuse the saved speech clips.",
            )


def render_book(
    service: ApplicationService, publication_id: str, job_id: str, *, live: bool
) -> BookExport | None:
    directory = service.publication_directory(publication_id) / "exports" / "books"
    with section_render_lock(directory, wait=True):
        started = service.store.update_job(
            job_id, if_status=("queued",), status="running", message="Rendering the book"
        )
        if started:
            return _render_book(service, publication_id, job_id, live=live)
    return None


def _render_book(
    service: ApplicationService, publication_id: str, job_id: str, *, live: bool
) -> BookExport | None:
    store = service.store
    directory = service.publication_directory(publication_id)
    phase = "Loading publication"
    try:
        publication = service.load_publication(publication_id)
        sections = narrated_sections(publication)
        renders = []
        for number, section in enumerate(sections, start=1):
            phase = f"Rendering chapter {number} of {len(sections)}"
            store.update_job(
                job_id,
                status="running",
                progress=(number - 1) / (len(sections) + 1),
                message=f"Chapter {number} of {len(sections)} · {section.title}",
            )
            manuscript = service.load_manuscript(publication_id, section.id)
            if manuscript is None:
                raise ValueError(f"Prepare {section.title} before generating audio.")
            plan = service.plan_synthesis(publication_id, section.id)
            render_id = None
            if all(clip.cached for clip in plan.clips):
                render_id = matching_render(
                    store,
                    publication,
                    directory,
                    manuscript,
                    tuple(clip.chunk.id for clip in plan.clips),
                )
            if render_id is None:
                _, render_id = service.synthesize(
                    publication_id, section.id, live=live, parent_job_id=job_id
                )
            renders.append(render_id)
        store.update_job(job_id, progress=0.95, message="Packaging the chaptered M4B")
        phase = "Packaging the chaptered M4B"
        result = export_book(
            store=store,
            publication=publication,
            directory=directory,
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
        store.fail_job(job_id, exc, "Audiobook render stopped", Phase=phase)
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
            audio = book_audio_path(file.parent, manifest)
            converted = []
            with suppress(AudioPackagingError, OSError):
                converted = [key for key in FORMATS if delivery_ready(delivery_path(audio, key))]
            last = manifest["chapters"][-1]
            exports.append(
                {
                    "id": file.parent.name,
                    "title": clean_source_title(manifest["title"]) or "Audiobook",
                    "chapter_count": len(manifest["chapters"]),
                    "chapters": manifest["chapters"],
                    "partial": bool(manifest.get("partial", False)),
                    "seconds": last["end_ms"] // 1_000,
                    "modified": file.stat().st_mtime,
                    "voices": _book_voices(manifest, store),
                    "converted_formats": converted,
                }
            )
        except (AttributeError, OSError, ValueError, KeyError, IndexError, TypeError):
            continue
    return sorted(exports, key=lambda item: item["modified"], reverse=True)
