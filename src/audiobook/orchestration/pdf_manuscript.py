"""Find PDF readings and project their cleanup from the immutable source IR."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Set
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from audiobook.domain.models import (
    HeadingBlock,
    NarrationManuscript,
    ParagraphBlock,
    Publication,
    Section,
    SourceLocator,
    TableBlock,
)
from audiobook.editorial.end_matter import end_matter_heading, terminal_section_ids, trim_end_matter
from audiobook.editorial.manual import initial_replacement
from audiobook.editorial.manuscript import replacement_entry
from audiobook.editorial.pdf_cleanup import clean_pdf_pages
from audiobook.editorial.pdf_issue import issue_article_pages
from audiobook.ingestion.pdf_notes import issue_footnote_indices
from audiobook.ingestion.pdf_tables import PDFTable, extract_pdf_tables, recover_ruled_tables
from audiobook.packaging.anthology import Reading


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
def retained_publication(ir_path: Path) -> Publication:
    return Publication.from_versioned_json(ir_path.read_text(encoding="utf-8"))


@lru_cache(maxsize=8)
def source_cleanup(ir_path: Path) -> dict[str, dict[str, tuple[str, str]]]:
    publication = retained_publication(ir_path)
    skip = terminal_section_ids(publication.sections)
    return {
        section.id: section_cleanup(section, omit=section.id in skip)
        for section in publication.sections
    }


def _extracted_text(block: ParagraphBlock) -> str:
    return "".join(ET.fromstring(block.raw_xml).itertext()) if block.raw_xml else block.text


def pdf_draft_pages(reading: Reading, source_dir: Path) -> tuple[tuple[str, ...], ...]:
    pages = tuple(part.paragraphs for part in reading.parts)
    if not reading.evidence_file or Path(reading.evidence_file).suffix.lower() != ".pdf":
        return pages
    source = source_dir / reading.evidence_file
    article = issue_article_pages(pages, source.name)
    if article is None:
        return clean_pdf_pages(pages)
    selected = {}
    numbers = {}
    for index in article:
        heading = reading.parts[index].heading or ""
        if match := re.fullmatch(r"Page (\d+)", heading):
            numbers[index] = int(match[1])
            selected[numbers[index]] = tuple(
                line for part in pages[index] for line in part.splitlines()
            )
    notes = issue_footnote_indices(source, selected)
    filtered = tuple(
        _omit_footnotes(page, notes.get(numbers.get(index, 0), frozenset()))
        for index, page in enumerate(pages)
    )
    return clean_pdf_pages(filtered, article_pages=article)


def _omit_footnotes(parts: tuple[str, ...], note_indices: Set[int]) -> tuple[str, ...]:
    if not note_indices:
        return parts
    next_line = 0
    kept = []
    for part in parts:
        lines = part.splitlines()
        kept.append(
            "\n".join(line for i, line in enumerate(lines, next_line) if i not in note_indices)
        )
        next_line += len(lines)
    return tuple(kept)


def section_cleanup(section: Section, *, omit: bool = False) -> dict[str, tuple[str, str]]:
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


@dataclass(frozen=True)
class PDFReadingProjection:
    cleanup: dict[str, tuple[str, str]]
    tables: tuple[tuple[str, TableBlock], ...]
    article_pdf_pages: tuple[int, int] | None

    def section_with_tables(self, section: Section) -> Section:
        tables_by_anchor: dict[str, list[TableBlock]] = {}
        for anchor, table in self.tables:
            tables_by_anchor.setdefault(anchor, []).append(table)
        blocks = tuple(
            item
            for block in section.blocks
            for item in (block, *tables_by_anchor.get(block.id, ()))
        )
        return section.model_copy(update={"blocks": blocks}) if self.tables else section

    def manuscript_with_tables(self, draft: NarrationManuscript) -> NarrationManuscript:
        if not self.tables:
            return draft
        present = {entry.source_block_id for entry in draft.entries}
        insertions = {}
        replacements = list(draft.replacements)
        for anchor, table in self.tables:
            if table.id not in present and (replacement := initial_replacement(table)):
                insertions.setdefault(anchor, []).append(replacement_entry(replacement))
                replacements.append(replacement)
        if not insertions:
            return draft
        entries = [
            item
            for entry in draft.entries
            for item in (entry, *insertions.get(entry.source_block_id, ()))
        ]
        return draft.model_copy(update={"entries": entries, "replacements": replacements})


def read_pdf_projection(section: Section, source: Path) -> PDFReadingProjection:
    try:
        mtime = source.stat().st_mtime_ns
    except OSError:
        mtime = None
    return _pdf_projection(section, source, mtime)


@lru_cache(maxsize=32)
def _pdf_projection(
    section: Section, source: Path, source_mtime: int | None
) -> PDFReadingProjection:
    pages: dict[int, list[ParagraphBlock]] = {}
    for block in section.blocks:
        if isinstance(block, HeadingBlock) and block.level == 2:
            if match := re.fullmatch(r"Page (\d+)", block.text):
                pages[int(match[1])] = []
        elif pages and isinstance(block, ParagraphBlock) and not block.presenter_role:
            pages[next(reversed(pages))].append(block)
    lines = {
        number: tuple((block, tuple(_extracted_text(block).splitlines())) for block in blocks)
        for number, blocks in pages.items()
    }
    flat = {
        number: tuple(line for _, paragraph in parts for line in paragraph)
        for number, parts in lines.items()
    }
    article = issue_article_pages(tuple(flat.values()), source.name)
    numbers = tuple(pages)
    kept = flat if article is None else {numbers[i]: flat[numbers[i]] for i in article}
    notes = issue_footnote_indices(source, kept) if article is not None and source_mtime else {}
    removed = {page: set(notes.get(page, ())) for page in pages}
    tables = []
    if source_mtime is not None and kept:
        for table in _source_tables(source, kept):
            first = table.spans[0]
            block_by_line = [block for block, paragraph in lines[first.page] for _ in paragraph]
            anchor = block_by_line[first.start_line]
            last = table.spans[-1]
            label = table.label
            key = f"{anchor.id}:{label}:{first.start_line}"
            identifier = "pdf-table-" + hashlib.sha256(key.encode()).hexdigest()[:16]
            locator = SourceLocator(
                source_format="pdf",
                source_file=source.name,
                section_id=section.id,
                element_id=label,
                page_start=first.page,
                page_end=last.page,
                xpath=f"PDF page {first.page}"
                if first.page == last.page
                else f"PDF pages {first.page}–{last.page}",
            )
            tables.append(
                (
                    anchor.id,
                    TableBlock(
                        id=identifier,
                        ordinal=anchor.ordinal,
                        source=locator,
                        original_identifier=label,
                        label=label,
                        caption=table.caption,
                        headers=(table.header,),
                        rows=table.rows,
                        notes=table.notes,
                    ),
                )
            )
            for span in table.spans:
                removed[span.page].update(range(span.start_line, span.end_line))

    filtered = []
    for number, parts in lines.items():
        offset = 0
        page_text = []
        for _, paragraph in parts:
            page_text.append(
                "\n".join(
                    line
                    for index, line in enumerate(paragraph, offset)
                    if index not in removed[number]
                )
            )
            offset += len(paragraph)
        filtered.append(tuple(page_text))
    cleaned = clean_pdf_pages(tuple(filtered), article_pages=article)
    cleanup = {
        block.id: (block.text, text)
        for page, cleaned_page in zip(pages.values(), cleaned, strict=True)
        for block, text in zip(page, cleaned_page, strict=True)
        if text != block.text
    }
    article_pdf_pages = (numbers[article.start], numbers[article.stop - 1]) if article else None
    return PDFReadingProjection(cleanup, tuple(tables), article_pdf_pages)


def _source_tables(source: Path, flat: dict[int, tuple[str, ...]]) -> tuple[PDFTable, ...]:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:
        return ()

    @lru_cache(maxsize=1)
    def pdf() -> PdfReader:
        return PdfReader(source)

    def page_layout(number: int) -> str:
        reader = pdf()
        if reader.is_encrypted or not 1 <= number <= len(reader.pages):
            return ""
        return reader.pages[number - 1].extract_text(extraction_mode="layout")

    try:
        return recover_ruled_tables(source, flat, extract_pdf_tables(flat, page_layout))
    except (OSError, PyPdfError, ValueError):
        # A missing or unreadable retained PDF must not make the book inaccessible.
        return ()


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
