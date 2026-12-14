from __future__ import annotations

import hashlib
import json
from collections import Counter
from contextlib import suppress
from datetime import date
from math import ceil
from pathlib import Path
from shutil import copyfile, rmtree
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from uuid import uuid4

from audiobook.domain.chapters import is_presenter_bookend
from audiobook.domain.models import Publication, Section
from audiobook.domain.titles import clean_source_title
from audiobook.ingestion import ingest
from audiobook.orchestration.intake import _source, _summaries
from audiobook.orchestration.library import narrated_sections
from audiobook.orchestration.speech import section_render_lock
from audiobook.orchestration.spending import SpeechBudget
from audiobook.packaging.anthology import AnthologyManifest, Reading, build_anthology_epub
from audiobook.providers.contracts import DraftProvider

if TYPE_CHECKING:
    from audiobook.orchestration.service import ApplicationService

READING_WORDS_PER_MINUTE = 150
TECHNICAL_ITEMS = {
    "figure": ("figure or plot", "figures and plots"),
    "table": ("table", "tables"),
    "equation": ("equation", "equations"),
    "pseudocode": ("algorithm", "algorithms"),
}


def collection_project(workspace: Path, publication_id: str) -> dict | None:
    for path in (workspace / "intake").glob("*/project.json"):
        with suppress(OSError, ValueError, TypeError):
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or record.get("kind") != "collection":
                continue
            if publication_id in (
                record.get("original_id"),
                record.get("summary_id"),
                record.get("publication_id"),
            ):
                return record
    return None


def collection_chapters(
    service: ApplicationService, publication: Publication, *, with_statistics: bool = False
) -> list[dict]:
    rows = service.store.collection_sources(publication.id)
    added = [
        Section.model_validate_json(row["section_json"]) for row in rows if row["section_json"]
    ]
    active = {item.id: item for item in publication.sections}
    retained = [*service.store.load_publication(publication.id).sections, *added]
    titles = service.store.section_titles(publication.id)
    return [
        {
            "id": item.id,
            "title": titles.get(item.id) or clean_source_title(item.title) or "Untitled chapter",
            "included": item.id in active,
            **(
                _source_statistics(
                    service, publication.id, active.get(item.id, item), item.id in active
                )
                if with_statistics
                else {}
            ),
        }
        for item in retained
        if not is_presenter_bookend(item)
    ]


def _source_statistics(
    service: ApplicationService, publication_id: str, section: Section, included: bool
) -> dict:
    if not included and (projection := service.pdf_projection(publication_id, section.id)):
        section = projection.section_with_tables(section)
    manuscript = service.load_manuscript(publication_id, section.id)
    words = (
        sum(
            len(entry.text.split())
            for entry in manuscript.entries
            if entry.entry_type != "presenter_prose"
        )
        if manuscript is not None
        else None
    )
    counts = Counter(block.kind for block in section.blocks if block.kind in TECHNICAL_ITEMS)
    return {
        "words": words,
        "minutes": ceil(words / READING_WORDS_PER_MINUTE) if words else 0,
        "technical_count": counts.total(),
        "technical_breakdown": ", ".join(
            f"{counts[kind]} {labels[counts[kind] != 1]}"
            for kind, labels in TECHNICAL_ITEMS.items()
            if counts[kind]
        ),
    }


def _ensure_idle(service: ApplicationService, publication_id: str) -> None:
    if any(
        job["publication_id"] == publication_id and job["status"] in {"queued", "running"}
        for job in service.store.list_jobs(limit=0)
    ):
        raise ValueError("Wait for this book’s processing to finish before changing its sources.")


def set_source_included(
    service: ApplicationService, publication_id: str, section_id: str, *, include: bool
) -> None:
    directory = service.publication_directory(publication_id)
    with section_render_lock(directory / "exports" / "books"):
        if collection_project(service.config.workspace, publication_id) is None:
            raise ValueError("Source changes are available for collections of readings.")
        _ensure_idle(service, publication_id)
        publication = service.load_publication(publication_id)
        chapters = collection_chapters(service, publication)
        if not any(item["id"] == section_id for item in chapters):
            raise ValueError("This source does not belong to the collection.")
        reading_ids = {
            item.id for item in narrated_sections(publication) if not is_presenter_bookend(item)
        }
        if not include and section_id in reading_ids and len(reading_ids) == 1:
            raise ValueError(
                "Keep at least one reading in the collection. Add another source first."
            )
        service.store.include_collection_source(publication_id, section_id, include)


def add_sources(
    service: ApplicationService,
    publication_id: str,
    sources: tuple[Path, ...],
    *,
    provider: DraftProvider | None = None,
    budget: SpeechBudget | None = None,
    limit: float = 0,
) -> None:
    project = collection_project(service.config.workspace, publication_id)
    if project is None:
        raise ValueError("Source changes are available for collections of readings.")
    if not sources:
        raise ValueError("Choose at least one source to add.")
    publication = service.load_publication(publication_id)
    directory = service.publication_directory(publication_id)
    with section_render_lock(directory / "exports" / "books"):
        _ensure_idle(service, publication_id)
        collection_dir = directory / "collection-sources"
        collection_dir.mkdir(exist_ok=True)
        batch = collection_dir / uuid4().hex
        with TemporaryDirectory(dir=collection_dir, prefix=".incoming-") as incoming:
            staged = Path(incoming) / "sources"
            staged.mkdir()
            files = {}
            readings = []
            for source in sources:
                title, author, parts = _source(source, service.config.pdf_ocr_helper)
                identifier = f"reading-{uuid4().hex[:12]}"
                relative = Path(identifier) / source.name
                target = staged / relative
                target.parent.mkdir()
                copyfile(source, target)
                with target.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                files[identifier] = relative
                readings.append(
                    Reading(
                        id=identifier,
                        title=title,
                        author=author,
                        date="Source date not supplied",
                        access="Reader-supplied local source",
                        coverage="Extracted prose for review",
                        rights="Provided by the reader for personal listening",
                        mode="full-text",
                        evidence_file=relative.as_posix(),
                        evidence_sha256=digest,
                        parts=parts,
                    )
                )
            if project.get("summary_id") == publication_id:
                if provider is None or budget is None:
                    raise ValueError(
                        "Approve an OpenAI draft limit to add to this summary edition."
                    )
                readings = list(
                    _summaries(
                        tuple(readings),
                        project.get("brief", ""),
                        provider,
                        budget,
                        limit,
                        source_dir=staged,
                    )
                )
            manifest = AnthologyManifest(
                id="studio-book",
                title=publication.metadata.title,
                editor=", ".join(publication.metadata.authors) or "Audiobook Studio",
                edition_date=date.today(),
                description="Added readings",
                readings=tuple(readings),
            )
            bundle = build_anthology_epub(manifest, staged / "source.epub")
            rows = [
                (section.id, section.model_dump_json(), str(batch / files[section.id]))
                for section in ingest(bundle).sections
            ]
            staged.rename(batch)
        try:
            service.store.add_collection_sources(publication_id, rows)
        except Exception:
            rmtree(batch, ignore_errors=True)
            raise
        for section_id, _, _ in rows:
            service.prepare(publication_id, section_id)
