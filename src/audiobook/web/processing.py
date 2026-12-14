"""Present the jobs for an audiobook run together in the processing views."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import suppress
from functools import cache
from pathlib import Path

from audiobook.domain.titles import clean_source_title
from audiobook.orchestration.pdf_manuscript import retained_publication
from audiobook.orchestration.service import ApplicationService

_ACTIVE = {"queued", "running", "paused"}


def _legacy_chapter_jobs(service: ApplicationService, book: dict) -> tuple[str, ...]:
    # Older completed runs record the rendered jobs in the saved chapter index.
    if book["stage"] != "book" or book["status"] != "completed" or not book["output_path"]:
        return ()
    with suppress(AttributeError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        root = service.publication_directory(book["publication_id"]) / "exports" / "books"
        directory = Path(book["output_path"]).resolve().parent
        manifest = (directory / "chapters.json").resolve()
        if directory.parent != root.resolve() or manifest.parent != directory:
            return ()
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data.get("publication_id") == book["publication_id"]:
            return tuple(
                chapter["render_job_id"]
                for chapter in data["chapters"]
                if isinstance(chapter.get("render_job_id"), str)
            )
    return ()


def processing_groups(service: ApplicationService, jobs: list[dict]) -> list[dict]:
    by_id = {job["id"]: job for job in jobs}
    parents = {job["id"]: job["parent_job_id"] for job in jobs if job["parent_job_id"] in by_id}
    for book in jobs:
        for identifier in _legacy_chapter_jobs(service, book):
            child = by_id.get(identifier)
            if (
                child
                and not child["parent_job_id"]
                and child["stage"] == "speech"
                and child["publication_id"] == book["publication_id"]
                and book["created_at"] <= child["created_at"] <= book["updated_at"]
            ):
                parents.setdefault(identifier, book["id"])

    @cache
    def chapter_titles(publication_id: str) -> dict[str, str]:
        titles = {}
        with suppress(OSError, ValueError):
            path = service.publication_directory(publication_id) / "publication.json"
            titles.update(
                (section.id, section.title) for section in retained_publication(path).sections
            )
        for item in service.store.collection_sources(publication_id):
            if item["section_json"]:
                with suppress(AttributeError, ValueError):
                    title = json.loads(item["section_json"]).get("title")
                    if isinstance(title, str):
                        titles[item["section_id"]] = title
        titles.update(service.store.section_titles(publication_id))
        return titles

    children = defaultdict(list)
    for identifier, parent in parents.items():
        child = by_id[identifier]
        title = chapter_titles(child["publication_id"]).get(child["section_id"], "")
        children[parent].append({**child, "chapter_title": clean_source_title(title)})

    groups = []
    for job in jobs:
        if job["id"] not in parents:
            chapters = sorted(children[job["id"]], key=lambda child: child["created_at"])
            groups.append(
                {
                    "job": job,
                    "chapters": chapters,
                    "active": job["status"] in _ACTIVE
                    or any(chapter["status"] in _ACTIVE for chapter in chapters),
                }
            )
    return groups
