"""Find PDF readings and project their cleanup from the immutable source IR."""

from __future__ import annotations

import json
import re
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from audiobook.domain.models import (
    HeadingBlock,
    NarrationManuscript,
    ParagraphBlock,
    Publication,
    Section,
)
from audiobook.editorial.end_matter import end_matter_heading, terminal_section_ids, trim_end_matter
from audiobook.editorial.pdf_cleanup import clean_pdf_pages


def pdf_sources(workspace: Path, publication_id: str) -> dict[str, Path]:
    for path in (workspace / "intake").glob("*/project.json"):
        with suppress(OSError, ValueError, TypeError):
            project = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(project, dict) or project.get("original_id") != publication_id:
                continue
            root = path.parent.resolve()
            names = project.get("sources", ())
            if project.get("kind") != "collection":
                names = names[:1]
            sources = {}
            for index, name in enumerate(names, 1):
                source = (root / name).resolve()
                if source.suffix.lower() == ".pdf" and source.is_relative_to(root):
                    sources[f"reading-{index:02d}"] = source
            return sources
    return {}


@lru_cache(maxsize=8)
def source_cleanup(
    ir_path: Path, section_ids: tuple[str, ...]
) -> dict[str, dict[str, tuple[str, str]]]:
    publication = Publication.from_versioned_json(ir_path.read_text(encoding="utf-8"))
    skip = terminal_section_ids(publication.sections)
    return {
        section.id: section_cleanup(section, pdf=section.id in section_ids, omit=section.id in skip)
        for section in publication.sections
    }


def _extracted_text(block: ParagraphBlock) -> str:
    return "".join(ET.fromstring(block.raw_xml).itertext()) if block.raw_xml else block.text


def section_cleanup(
    section: Section, *, pdf: bool = False, omit: bool = False
) -> dict[str, tuple[str, str]]:
    if pdf:
        return section_pdf_cleanup(section)
    paragraphs = [
        block
        for block in section.blocks
        if isinstance(block, ParagraphBlock) and not block.presenter_role
    ]
    if omit:
        return {block.id: (block.text, "") for block in paragraphs}
    for index, block in enumerate(section.blocks):
        if (
            index >= len(section.blocks) * 3 // 4
            and isinstance(block, HeadingBlock)
            and block.level > 1
            and end_matter_heading(block.text)
        ):
            return {
                part.id: (part.text, "")
                for part in section.blocks[index + 1 :]
                if isinstance(part, ParagraphBlock) and not part.presenter_role
            }
    lines = [
        [line.strip() for line in _extracted_text(block).splitlines() if line.strip()]
        for block in paragraphs
    ]
    # Generated anthology chapters retain Markdown/plain-text line breaks.
    if not any(end_matter_heading(line) for part in lines for line in part):
        return {}
    trim_end_matter([lines])
    return {
        block.id: (block.text, text)
        for block, part in zip(paragraphs, lines, strict=True)
        if (text := " ".join(" ".join(part).split())) != block.text
    }


def section_pdf_cleanup(section: Section) -> dict[str, tuple[str, str]]:
    pages: list[list[ParagraphBlock]] = []
    for block in section.blocks:
        if isinstance(block, HeadingBlock) and block.level == 2:
            if re.fullmatch(r"Page \d+", block.text):
                pages.append([])
        elif pages and isinstance(block, ParagraphBlock) and not block.presenter_role:
            pages[-1].append(block)
    cleaned = clean_pdf_pages(
        tuple(tuple(_extracted_text(block) for block in page) for page in pages)
    )
    return {
        block.id: (block.text, text)
        for page, cleaned_page in zip(pages, cleaned, strict=True)
        for block, text in zip(page, cleaned_page, strict=True)
        if text != block.text
    }


def narration_after_cleanup(
    manuscript: NarrationManuscript, cleanup: dict[str, tuple[str, str]]
) -> NarrationManuscript:
    if not cleanup:
        return manuscript
    entries = []
    for entry in manuscript.entries:
        change = cleanup.get(entry.source_block_id)
        if (
            not change
            or entry.edited
            or entry.entry_type != "source_prose"
            or entry.text != change[0]
        ):
            entries.append(entry)
        elif change[1]:
            entries.append(entry.model_copy(update={"text": change[1]}))
    return manuscript.model_copy(update={"entries": entries})
