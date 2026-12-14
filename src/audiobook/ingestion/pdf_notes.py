"""Identify footnotes in the two-column text layer of a scanned journal issue."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pypdf import PageObject

_NOTE_OPENING = re.compile(r"^(?:\d{1,2}\.\s+[^\d\s]|\*\s*(?:thanks|acknowledg))", re.I)


@dataclass(frozen=True)
class _Line:
    text: str
    x: float
    y: float
    size: float


def _positioned_lines(page: PageObject) -> list[_Line]:
    lines: list[_Line] = []
    pending: list[_Line] = []

    def finish_line() -> None:
        text = "".join(run.text for run in pending).strip()
        if text:
            first = next(run for run in pending if run.text.strip())
            longest = max(pending, key=lambda run: len(run.text.strip()))
            lines.append(_Line(text, first.x, first.y, longest.size))
        pending.clear()

    def collect(text, cm, tm, _font, size) -> None:
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        height = abs(tm[2] * cm[1] + tm[3] * cm[3]) * size
        for index, fragment in enumerate(text.split("\n")):
            if index:
                finish_line()
            if fragment:
                pending.append(_Line(fragment, x, y, height))

    page.extract_text(visitor_text=collect)
    finish_line()
    return lines


def _note_lines(lines: list[_Line], width: float, height: float) -> set[int]:
    frequencies = Counter(
        round(line.size, 1)
        for line in lines
        if len(line.text) >= 25 and 7.5 <= line.size <= 13 and height * 0.06 < line.y < height
    )
    minimum = max(5, sum(frequencies.values()) * 0.18)
    body_size = max((size for size, count in frequencies.items() if count >= minimum), default=0)
    small = {
        index: line
        for index, line in enumerate(lines)
        if 6 <= line.size <= body_size - 0.35 and height * 0.055 < line.y < height / 2
    }
    notes = set()
    for left in (True, False):
        column = {i: line for i, line in small.items() if (line.x < width / 2) == left}
        openings = [line.y for line in column.values() if _NOTE_OPENING.match(line.text)]
        if not openings:
            continue
        top = max(openings)
        if sum(line.y <= top + 0.5 for line in column.values()) < 3:
            continue
        # A numbered note can follow a continuation under this column's rule.
        # Accept contiguous small lines above it, stopping at the first gap.
        for y in sorted(line.y for line in column.values() if line.y > top + 0.5):
            if y - top > 1.65 * body_size:
                break
            top = y
        notes.update(i for i, line in column.items() if line.y <= top + 0.5)
    return notes


def issue_footnote_indices(
    source: Path, raw_pages: dict[int, tuple[str, ...]]
) -> dict[int, set[int]]:
    """Return line indices only where PDF positions agree with the retained text."""
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:
        return {}

    try:
        pdf = PdfReader(source)
        if pdf.is_encrypted:
            return {}
        notes = {}
        for number, raw_lines in raw_pages.items():
            if not 1 <= number <= len(pdf.pages):
                continue
            page = pdf.pages[number - 1]
            if page.rotation or page.mediabox.left or page.mediabox.bottom:
                continue
            positioned = _positioned_lines(page)
            retained = [
                (i, " ".join(line.split())) for i, line in enumerate(raw_lines) if line.strip()
            ]
            if [value for _, value in retained] != [
                " ".join(line.text.split()) for line in positioned
            ]:
                continue
            notes[number] = {
                retained[index][0]
                for index in _note_lines(
                    positioned, float(page.mediabox.width), float(page.mediabox.height)
                )
            }
        return notes
    except (OSError, PyPdfError, ValueError):
        return {}
