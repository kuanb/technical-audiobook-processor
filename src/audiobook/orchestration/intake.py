from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import ROUND_CEILING, Decimal
from functools import partial
from pathlib import Path
from uuid import uuid4

from audiobook.domain.models import ParagraphBlock, Publication
from audiobook.ingestion import ingest
from audiobook.orchestration.service import ApplicationService
from audiobook.orchestration.spending import SpeechBudget
from audiobook.packaging.anthology import (
    AnthologyManifest,
    Reading,
    ReadingPart,
    build_anthology_epub,
)
from audiobook.providers.contracts import DraftProvider, DraftRequest

STRUCTURED_FORMATS = {".epub", ".xml", ".jats"}
READING_FORMATS = STRUCTURED_FORMATS | {".pdf", ".txt", ".md"}


def _pdf_parts(path: Path) -> tuple[ReadingPart, ...]:
    from pypdf import PdfReader

    reader = PdfReader(path)
    if reader.is_encrypted:
        raise ValueError("Choose an unencrypted source PDF.")
    parts = []
    for number, page in enumerate(reader.pages, start=1):
        text = page.extract_text().strip()
        if not text:
            continue
        paragraphs = tuple(
            segment.strip() for segment in re.split(r"\n\s*\n", text) if segment.strip()
        )
        parts.append(ReadingPart(heading=f"Page {number}", paragraphs=paragraphs))
    if not parts:
        raise ValueError(
            "This PDF needs a text layer. Import a JATS file or a text-recognized copy."
        )
    return tuple(parts)


def _source(path: Path) -> tuple[str, str, tuple[ReadingPart, ...]]:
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
        parts = _pdf_parts(path)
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


def create_project(
    service: ApplicationService,
    *,
    title: str,
    brief: str,
    kind: str,
    sources: tuple[Path, ...],
    author: str = "",
    draft_provider: DraftProvider | None = None,
    budget: SpeechBudget | None = None,
    max_draft_cost: float = 0,
) -> Publication:
    if kind not in {"paper", "book", "collection"}:
        raise ValueError("Choose a paper, book, or collection.")
    if not sources:
        raise ValueError("Add the files you want to read or summarize.")
    if kind != "collection" and draft_provider is not None:
        raise ValueError("Choose Collection to draft summaries with OpenAI.")

    workspace = service.config.workspace
    job_directory = workspace / "intake" / uuid4().hex
    job_directory.mkdir(parents=True, exist_ok=True)
    if kind != "collection" and sources[0].suffix.lower() in STRUCTURED_FORMATS:
        if len(sources) > 2 or (len(sources) == 2 and sources[1].suffix.lower() != ".pdf"):
            raise ValueError("Choose one structured source and an optional companion PDF.")
        publication = service.import_publication(
            sources[0], visual_reference=sources[1] if len(sources) == 2 else None
        )
    else:
        if kind != "collection" and len(sources) != 1:
            raise ValueError("Choose one source file or select Collection.")
        title = title.strip()
        if not title:
            raise ValueError("Give the book a title.")
        originals = []
        for index, path in enumerate(sources, start=1):
            original = job_directory / f"reading-{index:02d}" / path.name
            original.parent.mkdir()
            with path.open("rb") as source, original.open("xb") as retained:
                while data := source.read(1_048_576):
                    retained.write(data)
            originals.append(original)
        readings = []
        drafts = []
        for index, path in enumerate(originals, start=1):
            label, source_author, parts = _source(path)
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
                    evidence_file=path.relative_to(job_directory).as_posix(),
                    evidence_sha256=digest,
                    parts=parts,
                )
            )
            drafts.append(
                DraftRequest(
                    request_id=uuid4().hex,
                    brief=brief,
                    source_label=f"{label} by {author or source_author}",
                    source_text="\n\n".join(p for part in parts for p in part.paragraphs),
                )
            )
        if draft_provider is not None and budget is not None:
            estimates = {
                item.request_id: draft_provider.estimate_cost(item).amount for item in drafts
            }
            required = _expense_limit(estimates)
            if required > max_draft_cost:
                raise ValueError(
                    f"The draft estimate is USD {required:.4f}. Set a covering run limit."
                )
            with budget.reserve("openai", estimates, max_draft_cost) as reservation:
                for index, (record, request) in enumerate(zip(readings, drafts, strict=True)):
                    result = reservation.submit(
                        "openai", request.request_id, partial(draft_provider.draft, request)
                    )
                    readings[index] = record.model_copy(
                        update={
                            "parts": (ReadingPart(paragraphs=result.paragraphs),),
                            "mode": "summary",
                            "coverage": "OpenAI summary draft. Review factual claims against the retained source.",
                        }
                    )
        manifest = AnthologyManifest(
            id="studio-book",
            title=title,
            editor=author.strip() or "Audiobook Studio",
            edition_date=date.today(),
            description=brief.strip() or "A personal listening edition.",
            readings=tuple(readings),
        )
        (job_directory / "manifest.json").write_text(
            manifest.model_dump_json(indent=2), encoding="utf-8"
        )
        epub = build_anthology_epub(manifest, job_directory / "source.epub")
        visual = sources[0] if len(sources) == 1 and sources[0].suffix.lower() == ".pdf" else None
        publication = service.import_publication(epub, visual_reference=visual)
    (job_directory / "project.json").write_text(
        json.dumps({"publication_id": publication.id, "brief": brief, "kind": kind}, indent=2),
        encoding="utf-8",
    )
    for section in publication.sections:
        if (
            any(block.kind not in {"citation", "heading"} for block in section.blocks)
            and service.load_manuscript(publication.id, section.id) is None
        ):
            service.prepare(publication.id, section.id)
    return publication
