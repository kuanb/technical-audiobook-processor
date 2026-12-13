from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from pydantic import TypeAdapter

from audiobook.domain.models import NarrationManuscript, Publication, RenderedSection, SpeechChunk
from audiobook.editorial.end_matter import terminal_section_ids
from audiobook.orchestration.store import StateStore
from audiobook.packaging.guide import build_book_guide
from audiobook.packaging.m4b import ChapterInput, assemble_m4b, audiobook_filename

CHUNK_ID = re.compile(r"chunk-[0-9a-f]{20}")
RENDER_ID = re.compile(r"job-[0-9a-f]{12}")
EXPORT_VARIANT = re.compile(r"[0-9a-f]{16}")
CHUNK_LIST = TypeAdapter(tuple[SpeechChunk, ...])


@dataclass(frozen=True, slots=True)
class BookExport:
    audio_path: Path
    manifest_path: Path
    guide_path: Path
    chapter_count: int
    partial: bool


def book_audio_path(directory: Path, manifest: dict) -> Path:
    filename = manifest.get("audio_file", "audiobook.m4b")
    if (
        not isinstance(filename, str)
        or not filename.endswith(".m4b")
        or Path(filename).name != filename
        or "\\" in filename
    ):
        raise ValueError("Invalid audiobook filename in the export manifest")
    path = (directory / filename).resolve()
    if path.parent != directory.resolve() or not path.is_file():
        raise ValueError("Audiobook file not found in the export directory")
    return path


def _legacy_render(
    job: dict, publication: Publication, section_dir: Path, expected_export: Path
) -> RenderedSection:
    output = Path(job["output_path"]).resolve()
    base = expected_export.resolve()
    if not output.is_relative_to(base) or output.name != "audiobook.mp3" or not output.is_file():
        raise ValueError("The completed render has no audio export for this section")
    if output.parent == base:
        manifest = section_dir / "chunks.json"
    else:
        variant = output.parent.name
        if not EXPORT_VARIANT.fullmatch(variant):
            raise ValueError("The completed render has an unrecognized artifact layout")
        manifest = section_dir / f"chunks-{variant}.json"

    manuscript_path = section_dir / "manuscript.json"
    audio_time = output.stat().st_mtime
    completed_at = datetime.fromisoformat(job["updated_at"])
    if (
        not manifest.is_file()
        or not manuscript_path.is_file()
        or manifest.stat().st_mtime > audio_time
        or manuscript_path.stat().st_mtime > audio_time
        or audio_time > completed_at.timestamp()
        or publication.imported_at > completed_at
    ):
        raise ValueError(
            "This older render no longer matches its input files. Choose a newer completed render."
        )
    return RenderedSection(
        publication_sha256=publication.source_sha256,
        manuscript=NarrationManuscript.model_validate_json(manuscript_path.read_bytes()),
        chunks=CHUNK_LIST.validate_json(manifest.read_bytes()),
    )


def read_render_snapshot(directory: Path, section_id: str, job_id: str) -> RenderedSection | None:
    if not RENDER_ID.fullmatch(job_id):
        return None
    root = (directory / "sections").resolve()
    path = (root / section_id / "renders" / f"{job_id}.json").resolve()
    if path.is_relative_to(root) and path.is_file():
        return RenderedSection.model_validate_json(path.read_bytes())
    return None


def _load_chapter(
    store: StateStore, publication: Publication, directory: Path, job_id: str
) -> tuple[ChapterInput, RenderedSection]:
    job = store.get_job(job_id)
    if (
        job["publication_id"] != publication.id
        or job["stage"] != "speech"
        or job["status"] != "completed"
        or not job["output_path"]
    ):
        raise ValueError(f"{job_id} is not a completed speech render for this publication")
    section = publication.section(job["section_id"])
    section_dir = directory / "sections" / section.id
    render = read_render_snapshot(directory, section.id, job_id)
    if render is None:
        render = _legacy_render(job, publication, section_dir, directory / "exports" / section.id)

    manuscript = render.manuscript
    if (
        manuscript.publication_id != publication.id
        or manuscript.section_id != section.id
        or render.publication_sha256 != publication.source_sha256
        or not render.chunks
    ):
        raise ValueError(f"Retained render {job_id} does not match this publication section")
    clips = []
    chunks_dir = (section_dir / "chunks").resolve()
    for ordinal, chunk in enumerate(render.chunks):
        if (
            chunk.ordinal != ordinal
            or chunk.manuscript_id != manuscript.id
            or not CHUNK_ID.fullmatch(chunk.id)
        ):
            raise ValueError(f"Invalid or out-of-order chunk manifest for {job_id}")
        path = (chunks_dir / f"{chunk.id}.wav").resolve()
        if not path.is_relative_to(chunks_dir) or not path.is_file():
            raise ValueError(f"Missing retained WAV clip for {section.title}: {chunk.id}")
        clips.append(path)
    return ChapterInput(section.id, manuscript.title, tuple(clips)), render


def matching_render(
    store: StateStore,
    publication: Publication,
    directory: Path,
    manuscript: NarrationManuscript,
    chunk_ids: tuple[str, ...],
) -> str | None:
    for job in store.list_completed_speech_jobs(publication.id, manuscript.section_id):
        try:
            _, render = _load_chapter(store, publication, directory, job["id"])
        except (KeyError, OSError, ValueError):
            continue
        if (
            render.manuscript.title == manuscript.title
            and render.manuscript.text == manuscript.text
            and tuple(chunk.id for chunk in render.chunks) == chunk_ids
        ):
            return job["id"]
    return None


def export_book(
    *,
    store: StateStore,
    publication: Publication,
    directory: Path,
    render_ids: list[str],
    allow_partial: bool,
    cover: Path | None = None,
) -> BookExport:
    selected = {}
    for job_id in render_ids:
        chapter, render = _load_chapter(store, publication, directory, job_id)
        if chapter.section_id in selected:
            raise ValueError(f"Choose exactly one render for {chapter.title}")
        selected[chapter.section_id] = (job_id, chapter, render)
    if not selected:
        raise ValueError("Choose at least one completed speech job with --render")

    sections_in_order = sorted(publication.sections, key=lambda section: section.ordinal)
    end_matter = terminal_section_ids(publication.sections)
    omitted = [
        section.id
        for section in sections_in_order
        if section.id not in selected
        and section.id not in end_matter
        and any(block.kind not in {"citation", "heading"} for block in section.blocks)
    ]
    partial = bool(omitted)
    if partial and not allow_partial:
        raise ValueError(
            f"{len(omitted)} narrated chapters were omitted. Use --partial to export a selection."
        )
    ordered = [selected[section.id] for section in sections_in_order if section.id in selected]
    chapters = tuple(item[1] for item in ordered)
    title = publication.metadata.title + (" (Partial audiobook)" if partial else "")
    filename = audiobook_filename(title)
    books = directory / "exports" / "books"
    books.mkdir(parents=True, exist_ok=True)
    target = books / f"{'partial-' if partial else ''}book-{uuid4().hex[:12]}"
    with TemporaryDirectory(dir=books) as temporary:
        staged = Path(temporary) / "export"
        audio = staged / filename
        timeline = assemble_m4b(
            chapters,
            audio,
            title=title,
            author=", ".join(publication.metadata.authors),
            cover=cover,
        )
        metadata = {
            "schema_version": "1.0",
            "publication_id": publication.id,
            "title": title,
            "audio_file": audio.name,
            "partial": partial,
            "omitted_section_ids": omitted,
            "voices": [
                {"provider": provider, "voice": voice}
                for provider, voice in sorted(
                    {
                        (chunk.provider, chunk.voice)
                        for _, _, render in ordered
                        for chunk in render.chunks
                    }
                )
            ],
            "chapters": [
                {
                    **asdict(timing),
                    "render_job_id": job_id,
                    "clips": [
                        {**asdict(clip), "chunk_id": chunk.id}
                        for clip, chunk in zip(timing.clips, render.chunks, strict=True)
                    ],
                }
                for (job_id, _, render), timing in zip(ordered, timeline, strict=True)
            ],
        }
        (staged / "chapters.json").write_text(
            json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
        )
        guide_data = tuple(
            (timing, render) for (_, _, render), timing in zip(ordered, timeline, strict=True)
        )
        build_book_guide(
            publication, title, guide_data, staged / "reference-guide.html", audio_filename=filename
        )
        staged.rename(target)

    store.add_activity(publication.id, "success", f"Exported {len(chapters)} M4B chapters")
    return BookExport(
        target / filename,
        target / "chapters.json",
        target / "reference-guide.html",
        len(chapters),
        partial,
    )
