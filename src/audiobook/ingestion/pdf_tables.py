"""Recover captioned tables from PDF layout and align them with retained prose."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

_CAPTION = re.compile(r"^(Table\s+\d+(?:\.\d+)*[a-z]?)(?:\s*[:.–—]\s*|\s+)(.+)$", re.I)
_CELL = re.compile(r"\S+(?: \S+)*")
_NOTE = re.compile(r"^(?:sources?:|notes?:|\([a-z]\)\s)", re.I)
_FOOTER = re.compile(
    r"^(?:page \d+ of \d+\s*$|printed from oxford scholarship online\b|\d+\s*$)", re.I
)
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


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
