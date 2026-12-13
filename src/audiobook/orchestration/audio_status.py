"""Compare the current manuscript with the narration retained for completed audio."""

from __future__ import annotations

from contextlib import suppress
from difflib import SequenceMatcher
from pathlib import Path

from audiobook.domain.models import NarrationManuscript, Publication
from audiobook.orchestration.book import read_render_snapshot
from audiobook.orchestration.library import narrated_sections
from audiobook.orchestration.service import ApplicationService


def _words_changed(
    previous: NarrationManuscript | None, current: NarrationManuscript | None
) -> tuple[int, int]:
    before = {entry.id: entry.text for entry in previous.entries} if previous else {}
    after = {entry.id: entry.text for entry in current.entries} if current else {}
    changed, total = 0, 0
    for identifier in before.keys() | after.keys():
        original, edited = before.get(identifier, ""), after.get(identifier, "")
        if original == edited:
            total += len(original.split())
            continue
        left, right = original.split(), edited.split()
        words = max(len(left), len(right))
        match = SequenceMatcher(None, left, right)
        changed += words - sum(block.size for block in match.get_matching_blocks())
        total += words
    return changed, total


def _percentage(changed: int, total: int) -> float:
    return max(0.1, round(100 * changed / total, 1)) if changed and total else 0.0


def _recorded_manuscript(
    directory: Path, publication: Publication, section_id: str, job_id: str
) -> NarrationManuscript | None:
    if job_id:
        with suppress(OSError, ValueError):
            snapshot = read_render_snapshot(directory, section_id, job_id)
            if (
                snapshot
                and snapshot.publication_sha256 == publication.source_sha256
                and snapshot.manuscript.publication_id == publication.id
                and snapshot.manuscript.section_id == section_id
            ):
                return snapshot.manuscript
    return None


def audio_status(
    service: ApplicationService, publication: Publication, export: dict | None
) -> dict:
    directory = service.publication_directory(publication.id)
    sections = narrated_sections(publication)
    old = {chapter["section_id"]: chapter for chapter in export["chapters"]} if export else {}
    current_ids = [section.id for section in sections]
    order_changed = [section_id for section_id in current_ids if section_id in old] != [
        section_id for section_id in old if section_id in current_ids
    ]
    rows = []
    changed, total = 0, 0
    for section in sections:
        current = service.load_manuscript(publication.id, section.id)
        chapter = old.get(section.id)
        job_id = chapter.get("render_job_id", "") if chapter else ""
        if not export:
            jobs = service.store.list_completed_speech_jobs(publication.id, section.id)
            job_id = jobs[0]["id"] if jobs else ""
        previous = _recorded_manuscript(directory, publication, section.id, job_id)
        comparable = current is not None and (previous is not None or (export and chapter is None))
        count, volume = _words_changed(previous, current) if comparable else (0, 0)
        if export:
            changed += count
            total += volume
        if current is None:
            status = "Prepare manuscript"
        elif export and chapter is None:
            status = "Added since export"
        elif not export and not job_id:
            status = "No audio yet"
        elif previous is None:
            status = "Audio comparison unavailable"
        elif previous.text != current.text:
            status = "Narration changed"
        elif previous.title != current.title:
            status = "Chapter title changed"
        else:
            status = "Up to date"
        rows.append(
            {
                "id": section.id,
                "title": section.title,
                "status": status,
                "percent": _percentage(count, volume) if comparable else None,
            }
        )

    for section_id, chapter in old.items():
        if section_id in current_ids:
            continue
        previous = _recorded_manuscript(
            directory, publication, section_id, chapter.get("render_job_id", "")
        )
        count, volume = _words_changed(previous, None)
        changed += count
        total += volume
        rows.append(
            {
                "id": None,
                "title": chapter["title"],
                "status": "Removed since export",
                "percent": 100.0 if previous is not None else None,
            }
        )

    complete = all(row["percent"] is not None for row in rows)
    return {
        "chapters": rows,
        "order_changed": order_changed,
        "outdated": bool(
            export
            and (
                order_changed
                or any(
                    row["status"] not in {"Up to date", "Audio comparison unavailable"}
                    for row in rows
                )
            )
        ),
        "unverified": bool(
            export and any(row["status"] == "Audio comparison unavailable" for row in rows)
        ),
        "percent": _percentage(changed, total) if export and complete else None,
    }
