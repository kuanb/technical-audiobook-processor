"""Recover captioned tables from PDF layout and align them with retained prose."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pdfplumber.page import Page
    from pdfplumber.table import Table

_CAPTION = re.compile(r"^(Table\s+\d+(?:\.\d+)*[a-z]?)(?:\s*[:.–—]\s*|\s+)(.+)$", re.I)
_CELL = re.compile(r"\S+(?: \S+)*")
_NOTE = re.compile(r"^(?:sources?:|notes?:|\([a-z]\)\s)", re.I)
_FOOTER = re.compile(
    r"^(?:page \d+ of \d+\s*$|printed from oxford scholarship online\b|\d+\s*$)", re.I
)
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_RULED_CAPTION = re.compile(r"^(Table\s+\d+(?:\.\d+)*[a-z]?)\s*[:.–—]\s*(\S.*)$", re.I)
_TABLE_DOI = re.compile(r"^https?://(?:dx\.)?doi\.org/\S+\.t0*(\d+)$", re.I)
_NUMBER = re.compile(r"[+−-]?(?:\d[\d,.]*|\.\d+)(?:\s*%|\*+)?")


@dataclass(frozen=True)
class PDFTableSpan:
    page: int
    start_line: int
    end_line: int


@dataclass(frozen=True)
class PDFTable:
    label: str
    caption: str
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    notes: tuple[str, ...]
    spans: tuple[PDFTableSpan, ...]


@dataclass(frozen=True)
class _Grid:
    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    notes: tuple[str, ...]
    lines: tuple[str, ...]
    end: int


def _groups(layout: str) -> list[tuple[str, ...]]:
    groups: list[list[str]] = []
    current: list[str] = []
    for line in layout.expandtabs().replace("\xa0", " ").splitlines():
        if line.strip():
            if current and _CAPTION.fullmatch(current[0].strip()) and len(_cells(line)) >= 3:
                groups.append(current)
                current = []
            current.append(line.rstrip())
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return [tuple(group) for group in groups]


def _cells(line: str) -> tuple[tuple[int, str], ...]:
    return tuple((match.start(), match[0]) for match in _CELL.finditer(line))


def _place(line: str, starts: tuple[int, ...]) -> tuple[str, ...] | None:
    values = [""] * len(starts)
    for offset, text in _cells(line):
        column = min(range(len(starts)), key=lambda index: abs(starts[index] - offset))
        left = starts[column]
        right = starts[column + 1] if column + 1 < len(starts) else None
        if offset < left - 3 or (right is not None and offset + len(text) > right + 2):
            return None
        if values[column]:
            return None
        values[column] = text
    return tuple(values)


def _joined(cells: list[tuple[str, ...]]) -> tuple[str, ...]:
    return tuple(" ".join(part for part in column if part) for column in zip(*cells, strict=True))


def _grid(groups: list[tuple[str, ...]], header_index: int, *, min_rows: int = 2) -> _Grid | None:
    if header_index >= len(groups):
        return None
    header_lines = groups[header_index]
    columns = max((_cells(line) for line in header_lines), key=len)
    if not 3 <= len(columns) <= 12:
        return None
    starts = tuple(offset for offset, _ in columns)
    header_parts = [_place(line, starts) for line in header_lines]
    if any(part is None for part in header_parts):
        return None
    header = _joined([part for part in header_parts if part is not None])
    if not all(header):
        return None

    rows = []
    notes = []
    consumed = list(header_lines)
    end = header_index + 1
    for index in range(end, len(groups)):
        group = groups[index]
        fields = []
        for offset, line in enumerate(group):
            margin_note = (
                line.startswith(" " * max(0, starts[0] - 1))
                and not line.startswith(" " * starts[0])
                and ";" in line
                and line.endswith(".")
            )
            if (_NOTE.match(line.strip()) or margin_note) and (rows or fields):
                notes.append(" ".join(part.strip() for part in group[offset:]))
                consumed.extend(group[offset:])
                break
            if notes:
                break
            cells = _place(line, starts)
            # An indented cell can occupy its own row. A lone leftmost cell is
            # insufficient evidence to absorb an adjoining paragraph.
            if cells is None or (not fields and not any(cells[1:])):
                break
            new_row = (cells[0] and any(cells[1:])) or (
                not cells[0] and any(cell in {"—", "–"} for cell in cells[1:])
            )
            if fields and new_row:
                rows.append(_joined(fields))
                fields = []
            fields.append(cells)
            consumed.append(line)
        if fields:
            rows.append(_joined(fields))
        if consumed[-1] == group[-1]:
            end = index + 1
            continue
        break
    if (
        end < len(groups)
        and not _CAPTION.match(groups[end][0].strip())
        and any(len(_cells(line)) >= 3 for line in groups[end])
    ):
        return None
    if len(rows) < min_rows or not any(
        sum(bool(cell) for cell in row) >= len(header) - 1 for row in rows
    ):
        return None
    return _Grid(header, tuple(rows), tuple(notes), tuple(consumed), end)


def _tokens(text: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFKC", text).casefold())


def _align(page: int, lines: tuple[str, ...], raw: tuple[str, ...]) -> PDFTableSpan | None:
    # Layout order can differ for wrapped cells, so require exact word and value
    # counts over a contiguous retained span before moving anything out of prose.
    expected = Counter(_tokens(" ".join(lines)))
    size = expected.total()
    beginning = _tokens(lines[0])[:2]
    for start, line in enumerate(raw):
        if _tokens(line)[:2] != beginning:
            continue
        observed: Counter[str] = Counter()
        count = 0
        for end in range(start, len(raw)):
            observed.update(tokens := _tokens(raw[end]))
            count += len(tokens)
            if count >= size:
                if count == size and observed == expected:
                    return PDFTableSpan(page, start, end + 1)
                break
    return None


def _continues(groups: list[tuple[str, ...]], grid: _Grid) -> bool:
    return not grid.notes and (
        grid.end == len(groups) or bool(_FOOTER.match(groups[grid.end][0].strip()))
    )


def _continuation(
    groups: list[tuple[str, ...]], label: str, header: tuple[str, ...]
) -> tuple[_Grid, tuple[str, ...]] | None:
    prefix = ()
    header_indices = range(min(2, len(groups)))
    for index in header_indices:
        if caption := _CAPTION.fullmatch(groups[index][0].strip()):
            if caption[1].casefold() != label.casefold():
                return None
            prefix = groups[index]
            header_indices = range(index + 1, index + 2)
            break
    for index in header_indices:
        if (grid := _grid(groups, index, min_rows=1)) and grid.header == header:
            return grid, prefix
    return None


def extract_pdf_tables(
    raw_pages: dict[int, tuple[str, ...]], page_layout: Callable[[int], str]
) -> tuple[PDFTable, ...]:
    """Extract a table only where layout and retained plain text agree."""
    grouped: dict[int, list[tuple[str, ...]]] = {}

    def groups_for(page: int) -> list[tuple[str, ...]]:
        if page not in grouped:
            grouped[page] = _groups(page_layout(page))
        return grouped[page]

    tables = []
    consumed: dict[int, set[int]] = {}
    for page, raw in sorted(raw_pages.items()):
        if not any(_CAPTION.match(line.strip()) for line in raw):
            continue
        groups = groups_for(page)
        for index, group in enumerate(groups):
            caption = _CAPTION.fullmatch(group[0].strip())
            if not caption:
                continue
            grid = _grid(groups, index + 1)
            if grid is None:
                continue
            span = _align(page, (*group, *grid.lines), raw)
            if span is None or consumed.get(page, set()).intersection(
                range(span.start_line, span.end_line)
            ):
                continue
            spans = [span]
            rows = list(grid.rows)
            notes = list(grid.notes)
            header = grid.header
            current_page = page
            current_groups = groups
            while _continues(current_groups, grid) and current_page + 1 in raw_pages:
                current_page += 1
                current_groups = groups_for(current_page)
                continuation = _continuation(current_groups, caption[1], header)
                if continuation is None:
                    break
                next_grid, prefix = continuation
                span = _align(current_page, (*prefix, *next_grid.lines), raw_pages[current_page])
                if span is None:
                    spans.clear()
                    break
                rows.extend(next_grid.rows)
                notes.extend(next_grid.notes)
                spans.append(span)
                grid = next_grid
            if spans:
                for span in spans:
                    consumed.setdefault(span.page, set()).update(
                        range(span.start_line, span.end_line)
                    )
                tables.append(
                    PDFTable(
                        caption[1],
                        " ".join([caption[2], *(line.strip() for line in group[1:])]),
                        header,
                        tuple(rows),
                        tuple(notes),
                        tuple(spans),
                    )
                )
    return tuple(tables)


def _ruled_grids(page: Page) -> Iterator[Table]:
    finder = page.debug_tablefinder()
    for grid in finder.tables:
        left, top, right, bottom = grid.bbox
        # Some tables omit both outside vertical borders. Extend the grid only
        # when its first and last horizontal rules agree on the full width.
        bounds = []
        for y in (top, bottom):
            rules = [
                (edge["x0"], edge["x1"])
                for edge in finder.edges
                if edge["orientation"] == "h"
                and abs(edge["top"] - y) < 1
                and edge["x0"] <= left + 1
                and edge["x1"] >= right - 1
            ]
            bounds.append(max(rules, key=lambda span: span[1] - span[0], default=(left, right)))
        (x0, x1), (end_left, end_right) = bounds
        if abs(x0 - end_left) < 1 and abs(x1 - end_right) < 1 and (x0 < left - 1 or x1 > right + 1):
            cropped = page.crop((x0, top, x1, bottom))
            expanded = cropped.find_tables({"explicit_vertical_lines": [x0, x1]})
            if len(expanded) == 1 and len(expanded[0].rows) == len(grid.rows):
                grid = expanded[0]
        yield grid


def _ruled_table(page: Page, grid: Table, raw: tuple[str, ...]) -> PDFTable | None:
    left, top, right, bottom = grid.bbox
    above = page.crop((left, max(page.bbox[1], top - 48), right, top))
    preceding = above.extract_text(x_tolerance=0.7).splitlines()
    caption_index = next(
        (i for i in reversed(range(len(preceding))) if _RULED_CAPTION.match(preceding[i])), None
    )
    if caption_index is None:
        return None
    caption_lines = preceding[caption_index:]
    match = _RULED_CAPTION.fullmatch(caption_lines[0])
    assert match is not None
    label, caption = match.groups()

    grid_text = grid.extract(x_tolerance=0.7)
    width = len(grid_text[0])
    if not 2 <= width <= 24:
        return None
    rows = [
        tuple(" ".join(cell.split()) if cell is not None else None for cell in row)
        for row in grid_text
    ]
    start = next(
        (
            i
            for i, (first, *values) in enumerate(rows[1:], 1)
            if any(_NUMBER.fullmatch(value or "") for value in values)
            or (first and not any(values))
        ),
        None,
    )
    if start is None or start > 4 or len(rows) - start < 2:
        return None

    span_lines = [*caption_lines, *(" ".join(cell or "" for cell in row) for row in rows)]
    below = page.crop((left, bottom, right, min(page.bbox[3], bottom + 36)))
    following = below.extract_text(x_tolerance=0.7).splitlines()
    label_number = label.split()[-1]
    footnote_end = next(
        (
            i + 1
            for i, line in enumerate(following)
            if (doi := _TABLE_DOI.fullmatch(line)) and doi[1] == label_number
        ),
        0,
    )
    notes = following[:footnote_end]
    span = _align(page.page_number, (*span_lines, *notes), raw)
    if span is None:
        return None

    headers = []
    for row in rows[:start]:
        previous = ""
        parts = []
        for cell in row:
            # A missing cell shares the previous heading across a ruled span.
            if cell is not None:
                previous = cell
            parts.append(previous)
        headers.append(tuple(parts))
    header = _joined(headers)
    if not all(header):
        return None
    return PDFTable(
        label,
        " ".join((caption, *caption_lines[1:])),
        header,
        tuple(tuple(cell or "" for cell in row) for row in rows[start:]),
        tuple(notes[:-1]),
        (span,),
    )


def recover_ruled_tables(
    source: Path, raw_pages: dict[int, tuple[str, ...]], tables: tuple[PDFTable, ...]
) -> tuple[PDFTable, ...]:
    """Use printed cell boundaries when spacing alone cannot recover a PDF table."""
    try:
        from pdfminer.psexceptions import PSException
        from pdfplumber import open as open_pdf
        from pdfplumber.utils.exceptions import PdfminerException
    except ImportError:
        return tables

    covered = {(span.page, table.label.casefold()) for table in tables for span in table.spans}
    candidates = [
        (page, raw)
        for page, raw in raw_pages.items()
        if any(
            (caption := _RULED_CAPTION.match(line.strip()))
            and (page, caption[1].casefold()) not in covered
            for line in raw
        )
    ]
    if not candidates:
        return tables

    found = list(tables)
    try:
        with open_pdf(source) as pdf:
            for number, raw in candidates:
                if not 1 <= number <= len(pdf.pages):
                    continue
                page = pdf.pages[number - 1]
                for grid in _ruled_grids(page):
                    table = _ruled_table(page, grid, raw)
                    if table is None or (number, table.label.casefold()) in covered:
                        continue
                    span = table.spans[0]
                    if any(
                        other.page == number
                        and other.start_line < span.end_line
                        and span.start_line < other.end_line
                        for item in found
                        for other in item.spans
                    ):
                        continue
                    found.append(table)
                    covered.add((number, table.label.casefold()))
    except (OSError, ValueError, PSException, PdfminerException):
        # Keep other recovered tables when a later page cannot be read.
        pass
    return tuple(sorted(found, key=lambda table: (table.spans[0].page, table.spans[0].start_line)))
