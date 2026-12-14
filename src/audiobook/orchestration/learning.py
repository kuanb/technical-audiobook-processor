"""Draft presenter passages around retained readings without replacing source prose."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from audiobook.domain.chapters import MODULE_CLOSING_ID, MODULE_INTRODUCTION_ID
from audiobook.domain.models import PresenterRole
from audiobook.domain.titles import clean_source_title
from audiobook.editorial.end_matter import end_matter_heading, trim_end_matter
from audiobook.orchestration.pdf_manuscript import pdf_draft_pages
from audiobook.orchestration.spending import SpeechBudget
from audiobook.packaging.anthology import AnthologyManifest, Reading, ReadingPart
from audiobook.providers.contracts import (
    LearningModuleProvider,
    LearningModuleRequest,
    LearningReading,
)


def _sample_evidence(reading: Reading, limit: int, source_dir: Path) -> str:
    pages = tuple(part.paragraphs for part in reading.parts)
    is_pdf = reading.evidence_file and Path(reading.evidence_file).suffix.lower() == ".pdf"
    if is_pdf:
        pages = pdf_draft_pages(reading, source_dir)
    else:
        parts = [
            [
                [line for line in paragraph.splitlines() if line.strip()]
                for paragraph in part.paragraphs
            ]
            for index, part in enumerate(reading.parts)
            if not (index >= len(reading.parts) * 3 // 4 and end_matter_heading(part.heading or ""))
        ]
        trim_end_matter(parts)
        pages = tuple(tuple(" ".join(lines) for lines in part) for part in parts)
    text = "\n\n".join(p for page in pages for p in page if p).encode("utf-8")
    if len(text) <= limit:
        return text.decode("utf-8")
    # Sample the opening, middle and end without changing the text kept in the manuscript.
    size = limit // 3
    middle = (len(text) - size) // 2
    return "\n\n[…]\n\n".join(
        part.decode("utf-8", errors="ignore")
        for part in (text[:size], text[middle : middle + size], text[-size:])
    )


def _presenter_part(role: PresenterRole, text: str, next_id: str | None = None) -> ReadingPart:
    paragraphs = tuple(part.strip() for part in text.split("\n\n") if part.strip())
    if not paragraphs:
        raise ValueError(
            f"OpenAI returned an empty presenter {role}. Try drafting the module again."
        )
    return ReadingPart(presenter_role=role, presenter_next_id=next_id, paragraphs=paragraphs)


def _bookend(identifier: str, title: str, part: ReadingPart) -> Reading:
    return Reading(
        id=identifier,
        title=title,
        author="Presenter",
        date="Drafted for this learning module",
        access="Studio manuscript",
        coverage="AI presenter draft for review",
        rights="Generated presenter narration",
        mode="full-text",
        parts=(part,),
    )


def draft_learning_module(
    manifest: AnthologyManifest,
    brief: str,
    choose_order: bool,
    provider: LearningModuleProvider,
    budget: SpeechBudget,
    run_limit: float,
    *,
    source_dir: Path,
) -> AnthologyManifest:
    limit = min(6_000, 64_000 // len(manifest.readings))
    request = LearningModuleRequest(
        request_id=uuid4().hex,
        title=manifest.title,
        brief=brief,
        choose_order=choose_order,
        readings=tuple(
            LearningReading(
                id=reading.id,
                title=clean_source_title(reading.title) or reading.id,
                author=reading.author,
                excerpt=_sample_evidence(reading, limit, source_dir),
            )
            for reading in manifest.readings
        ),
    )
    estimated = provider.estimate_learning_module(request).amount
    if estimated > run_limit:
        raise ValueError(f"The draft estimate is USD {estimated:.4f}. Set a covering run limit.")
    with budget.reserve("openai", {request.request_id: estimated}, run_limit) as reservation:
        script = reservation.submit(
            "openai", request.request_id, lambda: provider.draft_learning_module(request)
        ).script

    by_id = {reading.id: reading for reading in manifest.readings}

    def exact_ids(ids: Sequence[str]) -> bool:
        return len(ids) == len(by_id) and set(ids) == by_id.keys()

    if (
        not exact_ids(script.reading_order)
        or not exact_ids([item.reading_id for item in script.presenter])
        or (not choose_order and script.reading_order != tuple(by_id))
    ):
        raise ValueError(
            "OpenAI returned an inconsistent reading order. Try drafting the module again."
        )
    drafts = {draft.reading_id: draft for draft in script.presenter}
    readings = [
        _bookend(
            MODULE_INTRODUCTION_ID,
            "Learning module introduction",
            _presenter_part("introduction", script.introduction),
        )
    ]
    for index, reading_id in enumerate(script.reading_order):
        reading, draft = by_id[reading_id], drafts[reading_id]
        next_id = script.reading_order[index + 1] if index + 1 < len(script.reading_order) else None
        context = _presenter_part("context", draft.context)
        reflection = _presenter_part("reflection", draft.reflection)
        transition = (_presenter_part("transition", draft.transition, next_id),) if next_id else ()
        readings.append(
            reading.model_copy(update={"parts": (context, *reading.parts, reflection, *transition)})
        )
    readings.append(
        _bookend(
            MODULE_CLOSING_ID,
            "Learning module closing discussion",
            _presenter_part("closing", script.closing),
        )
    )
    return manifest.model_copy(update={"readings": tuple(readings)})
