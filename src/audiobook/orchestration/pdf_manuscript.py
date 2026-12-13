"""Find PDF readings and project their cleanup from the immutable source IR."""

from __future__ import annotations

import json
import re
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from audiobook.domain.models import HeadingBlock, NarrationManuscript, ParagraphBlock, Publication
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
def pdf_cleanup(
    ir_path: Path, section_ids: tuple[str, ...]
) -> dict[str, dict[str, tuple[str, str]]]:
    if not section_ids:
        return {}
    publication = Publication.from_versioned_json(ir_path.read_text(encoding="utf-8"))
    cleanup = {}
    for section in publication.sections:
        if section.id not in section_ids:
            continue
        pages: list[list[ParagraphBlock]] = []
        for block in section.blocks:
            if isinstance(block, HeadingBlock) and block.level == 2:
                if re.fullmatch(r"Page \d+", block.text):
                    pages.append([])
            elif pages and isinstance(block, ParagraphBlock):
                pages[-1].append(block)
        cleaned = clean_pdf_pages(
            tuple(
                tuple("".join(ET.fromstring(block.raw_xml).itertext()) for block in page)
                for page in pages
            )
        )
        cleanup[section.id] = {
            block.id: (block.text, text)
            for page, cleaned_page in zip(pages, cleaned, strict=True)
            for block, text in zip(page, cleaned_page, strict=True)
            if text != block.text
        }
    return cleanup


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
