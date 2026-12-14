from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Callable
from contextlib import suppress
from datetime import date
from decimal import ROUND_CEILING, Decimal
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import uuid4

from audiobook.domain.models import ParagraphBlock, Publication
from audiobook.domain.titles import clean_source_title, pdf_reading_title
from audiobook.ingestion import ingest
from audiobook.ingestion.pdf_ocr import recognize_pdf_pages
from audiobook.orchestration.learning import draft_learning_module
from audiobook.orchestration.library import narrated_sections
from audiobook.orchestration.pdf_manuscript import pdf_draft_pages
from audiobook.orchestration.service import ApplicationService, _file_lock, _write_atomic
from audiobook.orchestration.spending import SpeechBudget
from audiobook.packaging.anthology import (
    AnthologyManifest,
    Reading,
    ReadingPart,
    build_anthology_epub,
)
from audiobook.providers.contracts import DraftProvider, DraftRequest, LearningModuleProvider

STRUCTURED_FORMATS = {".epub", ".xml", ".jats"}
READING_FORMATS = STRUCTURED_FORMATS | {".pdf", ".txt", ".md"}
Edition = Literal["original", "summary", "both", "learning"]
SUMMARY_SUFFIX = " — OpenAI summary"


def _ignore_progress(_message: str) -> None:
    pass


def _pdf_parts(
    path: Path, ocr_helper: Path | None, progress: Callable[[str], None] = _ignore_progress
) -> tuple[str, tuple[ReadingPart, ...]]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(path)
    except PdfReadError as exc:
        raise ValueError(f"{path.name} could not be read as a PDF. Try a fresh copy.") from exc
    if reader.is_encrypted:
        raise ValueError(f"{path.name} is encrypted. Choose an unencrypted source PDF.")
    page_text = {number: page.extract_text().strip() for number, page in enumerate(reader.pages, 1)}
    missing = [number for number, text in page_text.items() if not text]
    if missing and ocr_helper is not None:
        pages = "page" if len(missing) == 1 else "pages"
        progress(f"Recognizing text on {len(missing)} scanned {pages} in {path.name}…")
        page_text.update(recognize_pdf_pages(ocr_helper, path, missing))
    parts = []
    for number, text in page_text.items():
        if not text:
            continue
        paragraphs = tuple(
            segment.strip() for segment in re.split(r"\n\s*\n", text) if segment.strip()
        )
        parts.append(ReadingPart(heading=f"Page {number}", paragraphs=paragraphs))
    if not parts:
        if ocr_helper is not None:
            raise ValueError(f"Local text recognition found no readable text in {path.name}.")
        raise ValueError(
            f"{path.name} has no selectable text. Import the publisher’s JATS XML or an OCR copy."
        )
    metadata = reader.metadata.title if reader.metadata else None
    return pdf_reading_title(metadata, page_text[1], path.stem), tuple(parts)


def _source(
    path: Path, ocr_helper: Path | None, progress: Callable[[str], None] = _ignore_progress
) -> tuple[str, str, tuple[ReadingPart, ...]]:
    suffix = path.suffix.lower()
    title = path.stem.replace("_", " ")
    author = "Source author not supplied"
    if suffix in STRUCTURED_FORMATS:
        publication = ingest(path)
        parts = tuple(
            ReadingPart(heading=section.title, paragraphs=paragraphs)
            for section in publication.sections
            if (
                paragraphs := tuple(
                    block.text for block in section.blocks if isinstance(block, ParagraphBlock)
                )
            )
        )
        title = publication.metadata.title
        author = ", ".join(publication.metadata.authors) or author
    elif suffix == ".pdf":
        title, parts = _pdf_parts(path, ocr_helper, progress)
    elif suffix in {".txt", ".md"}:
        text = path.read_text(encoding="utf-8-sig").strip()
        paragraphs = tuple(p.strip() for p in re.split(r"\n\s*\n", text) if p.strip())
        parts = (ReadingPart(paragraphs=paragraphs),) if paragraphs else ()
    else:
        raise ValueError("Use an EPUB, JATS XML, text PDF, Markdown, or plain text source.")
    if not parts:
        raise ValueError(f"No readable prose was found in {path.name}.")
    return title, author, parts


def _expense_limit(values: dict[str, float]) -> float:
    return float(
        sum(
            Decimal(str(amount)).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
            for amount in values.values()
        )
    )


def _retain_inputs(directory: Path, sources: tuple[Path, ...]) -> tuple[Path, ...]:
    originals = []
    for index, path in enumerate(sources, start=1):
        original = directory / f"reading-{index:02d}" / path.name
        original.parent.mkdir()
        shutil.copyfile(path, original)
        originals.append(original)
    return tuple(originals)


def _readings(
    directory: Path,
    originals: tuple[Path, ...],
    author: str,
    ocr_helper: Path | None,
    progress: Callable[[str], None] = _ignore_progress,
) -> tuple[Reading, ...]:
    readings = []
    for index, path in enumerate(originals, start=1):
        progress(f"Reading source {index} of {len(originals)} · {path.name}")
        label, source_author, parts = _source(path, ocr_helper, progress)
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        readings.append(
            Reading(
                id=f"reading-{index:02d}",
                title=label,
                author=author or source_author,
                date="Source date not supplied",
                access="Reader-supplied local source",
                coverage="Extracted prose for review",
                rights="Provided by the reader for personal listening",
                mode="full-text",
                evidence_file=path.relative_to(directory).as_posix(),
                evidence_sha256=digest,
                parts=parts,
            )
        )
    return tuple(readings)


def _summaries(
    readings: tuple[Reading, ...],
    brief: str,
    provider: DraftProvider,
    budget: SpeechBudget,
    run_limit: float,
    *,
    source_dir: Path,
) -> tuple[Reading, ...]:
    requests = []
    for reading in readings:
        pages = pdf_draft_pages(reading, source_dir)
        requests.append(
            DraftRequest(
                request_id=uuid4().hex,
                brief=brief,
                source_label=f"{reading.title} by {reading.author}",
                source_text="\n\n".join(text for page in pages for text in page if text),
            )
        )
    estimates = {item.request_id: provider.estimate_cost(item).amount for item in requests}
    required = _expense_limit(estimates)
    if required > run_limit:
        raise ValueError(f"The draft estimate is USD {required:.4f}. Set a covering run limit.")
    summaries = []
    with budget.reserve("openai", estimates, run_limit) as reservation:
        for reading, request in zip(readings, requests, strict=True):
            draft = reservation.submit(
                "openai", request.request_id, partial(provider.draft, request)
            )
            summaries.append(
                reading.model_copy(
                    update={
                        "parts": (ReadingPart(paragraphs=draft.paragraphs),),
                        "mode": "summary",
                        "coverage": "OpenAI summary draft. Review factual claims against the retained source.",
                    }
                )
            )
    return tuple(summaries)


def _import_readings(
    service: ApplicationService,
    directory: Path,
    manifest: AnthologyManifest,
    *,
    name: str,
    visual_reference: Path | None,
) -> Publication:
    epub = build_anthology_epub(manifest, directory / f"{name}.epub")
    return service.import_publication(epub, visual_reference=visual_reference)


def create_project(
    service: ApplicationService,
    *,
    title: str,
    brief: str,
    kind: str,
    sources: tuple[Path, ...],
    author: str = "",
    edition: Edition = "original",
    draft_provider: DraftProvider | None = None,
    learning_provider: LearningModuleProvider | None = None,
    choose_learning_order: bool = True,
    budget: SpeechBudget | None = None,
    max_draft_cost: float = 0,
    progress: Callable[[str], None] = _ignore_progress,
) -> Publication:
    if kind not in {"paper", "book", "collection"}:
        raise ValueError("Choose a paper, book, or collection.")
    if not sources:
        raise ValueError("Add the files you want to read or summarize.")
    structured = kind != "collection" and sources[0].suffix.lower() in STRUCTURED_FORMATS
    if structured and (
        len(sources) > 2 or (len(sources) == 2 and sources[1].suffix.lower() != ".pdf")
    ):
        raise ValueError("Choose one structured source and an optional companion PDF.")
    if not structured and kind != "collection" and len(sources) != 1:
        raise ValueError("Choose one source file or select Collection.")
    if edition == "learning":
        if kind != "collection" or len(sources) < 2:
            raise ValueError(
                "Choose Collection of readings and add at least two source files for a learning module."
            )
        if learning_provider is None or budget is None:
            raise ValueError(
                "Configure OpenAI and approve a draft limit to create a learning module."
            )
    if edition in {"summary", "both"} and (draft_provider is None or budget is None):
        raise ValueError("Configure OpenAI and approve a draft limit to create a summary.")
    title = title.strip()
    if not structured and not title and (kind != "paper" or sources[0].suffix.lower() != ".pdf"):
        raise ValueError("Give the book a title.")

    if edition == "original" and structured:
        progress(f"Reading {sources[0].name}…")
        original = service.import_publication(
            sources[0], visual_reference=sources[1] if len(sources) == 2 else None
        )
        _prepare_edition(service, original, progress)
        return original

    directory = service.config.workspace / "intake" / uuid4().hex
    directory.mkdir(parents=True)
    originals = _retain_inputs(directory, sources)
    readings = _readings(
        directory,
        originals[:1] if structured else originals,
        "" if edition == "learning" else author,
        service.config.pdf_ocr_helper,
        progress,
    )
    title = title or readings[0].title
    manifest = AnthologyManifest(
        id="studio-book",
        title=title,
        editor=author.strip() or "Audiobook Studio",
        edition_date=date.today(),
        description=brief.strip() or "A personal listening edition.",
        readings=readings,
    )
    summary_manifest = None
    learning_order = None
    if edition == "learning" and learning_provider is not None and budget is not None:
        progress("Preparing excerpts and drafting presenter passages with OpenAI…")
        manifest = draft_learning_module(
            manifest,
            brief,
            choose_learning_order,
            learning_provider,
            budget,
            max_draft_cost,
            source_dir=directory,
        )
        source_ids = {reading.id for reading in readings}
        learning_order = [reading.id for reading in manifest.readings if reading.id in source_ids]
    if edition in {"summary", "both"} and draft_provider is not None and budget is not None:
        progress("Drafting summaries with OpenAI…")
        draft_readings = _summaries(
            readings, brief, draft_provider, budget, max_draft_cost, source_dir=directory
        )
        summary_manifest = manifest.model_copy(
            update={"title": title + SUMMARY_SUFFIX, "readings": draft_readings}
        )
        _write_atomic(directory / "manifest.json", summary_manifest.model_dump_json(indent=2))
    elif not structured:
        _write_atomic(directory / "manifest.json", manifest.model_dump_json(indent=2))

    progress("Indexing the book…")
    visual = (
        originals[-1]
        if (structured or len(originals) == 1) and originals[-1].suffix.lower() == ".pdf"
        else None
    )
    original = None
    if edition != "summary":
        original = (
            service.import_publication(originals[0], visual_reference=visual)
            if structured
            else _import_readings(
                service, directory, manifest, name="source", visual_reference=visual
            )
        )
    summary = (
        _import_readings(
            service, directory, summary_manifest, name="summary", visual_reference=visual
        )
        if summary_manifest is not None
        else None
    )
    first = original or summary
    assert first is not None
    _write_atomic(
        directory / "project.json",
        json.dumps(
            {
                "publication_id": first.id,
                "original_id": original.id if original else None,
                "summary_id": summary.id if summary else None,
                **(
                    {"learning_order": learning_order, "learning_article_scoped": True}
                    if learning_order is not None
                    else {}
                ),
                "sources": [path.relative_to(directory).as_posix() for path in originals],
                "title": title,
                "brief": brief,
                "kind": kind,
            },
            indent=2,
        ),
    )
    for publication in (original, summary):
        if publication is not None:
            _prepare_edition(service, publication, progress)
    return first


def _prepare_edition(
    service: ApplicationService,
    publication: Publication,
    progress: Callable[[str], None] = _ignore_progress,
) -> None:
    sections = narrated_sections(publication)
    for index, section in enumerate(sections, 1):
        progress(
            f"Preparing chapter {index} of {len(sections)} · {clean_source_title(section.title)}"
        )
        if service.load_manuscript(publication.id, section.id) is None:
            service.prepare(publication.id, section.id)


def _summary_project(
    workspace: Path, publication_id: str
) -> tuple[Path, dict, AnthologyManifest] | None:
    for path in (workspace / "intake").glob("*/project.json"):
        with suppress(OSError, ValueError, TypeError):
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                continue
            if "summary_id" in record:
                if not record["summary_id"] or publication_id not in (
                    record["original_id"],
                    record["summary_id"],
                ):
                    continue
            elif record.get("publication_id") != publication_id:
                continue
            manifest = AnthologyManifest.model_validate_json(
                path.with_name("manifest.json").read_text(encoding="utf-8")
            )
            if any(reading.mode == "summary" for reading in manifest.readings):
                return path, record, manifest
    return None


def _retained_sources(path: Path, record: dict, manifest: AnthologyManifest) -> tuple[Path, ...]:
    directory = path.parent.resolve()
    names = record.get("sources") or [reading.evidence_file for reading in manifest.readings]
    sources = tuple((directory / name).resolve() for name in names if name)
    if (
        len(sources) != len(names)
        or not sources
        or any(not source.is_relative_to(directory) or not source.is_file() for source in sources)
    ):
        raise ValueError("The retained sources are unavailable. Import the originals again.")
    return sources


def edition_details(service: ApplicationService, publication_id: str) -> dict:
    project = _summary_project(service.config.workspace, publication_id)
    if project is None:
        return {}
    path, record, manifest = project
    summary_id = record.get("summary_id", record["publication_id"])
    original_id = record.get("original_id")
    is_summary = publication_id == summary_id
    other_id = original_id if is_summary else summary_id
    other = None
    if other_id:
        with suppress(KeyError):
            other = service.store.get_publication_record(other_id)
    can_recover = False
    if is_summary and not other:
        with suppress(OSError, ValueError, TypeError):
            can_recover = bool(_retained_sources(path, record, manifest))
    return {
        "summary_edition": is_summary,
        "other_edition": other,
        "can_recover_original": can_recover,
    }


def recover_original(service: ApplicationService, publication_id: str) -> Publication:
    project = _summary_project(service.config.workspace, publication_id)
    if project is None:
        raise ValueError("This publication has no saved OpenAI draft.")
    path, _, _ = project
    with _file_lock(path.with_suffix(".lock")):
        project = _summary_project(service.config.workspace, publication_id)
        if project is None:
            raise ValueError("This publication has no saved OpenAI draft.")
        path, record, manifest = project
        summary_id = record.get("summary_id", record["publication_id"])
        if publication_id != summary_id:
            raise ValueError("Open the summary edition to recover the original.")
        existing_id = record.get("original_id")
        if existing_id:
            with suppress(KeyError):
                publication = service.store.load_publication(existing_id, include_removed=True)
                service.store.restore_publication(publication.id)
                _prepare_edition(service, publication)
                return publication

        original = create_project(
            service,
            title=record.get("title", manifest.title),
            kind=record.get("kind", "collection"),
            sources=_retained_sources(path, record, manifest),
            brief=record.get("brief", ""),
            author=manifest.editor,
        )
        record.update(original_id=original.id, summary_id=summary_id)
        _write_atomic(path, json.dumps(record, indent=2))
        return original
