"""Select one reading from a scanned BCAS issue when the source identifies it."""

from __future__ import annotations

import re
from pathlib import Path

_ISSUE_NAME = re.compile(r"(.+?)[\s_-]+issue", re.I)
_CONTENTS_ENTRY = re.compile(r"^[^\w]*([^:–—]+?)\s+[-–—]\s*(\S.+)$")
_GENRE = re.compile(r"^(?:review(?: essay)?|article):\s*", re.I)
_CONTENTS_GENRE = re.compile(r"\s*/\s*(?:an?\s+)?(?:review(?: essay)?|article)\s*$", re.I)
_FOOTER = re.compile(
    r"^(?:\d+\s+)?©\s*BCAS\.\s+All rights reserved\.\s+"
    r"For non-commercial use only\.(?:\s+www\.bcasnet\.org)?$",
    re.I,
)


def _lines(page: tuple[str, ...]) -> list[str]:
    return [line.strip() for part in page for line in part.splitlines() if line.strip()]


def _words(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.replace("\u00ad", "").casefold()))


def _contents(cover: list[str]) -> list[tuple[str, str]]:
    lower = [line.casefold() for line in cover]
    if "contents" not in lower or "bcas/critical asian studies" not in lower:
        return []
    titles: list[tuple[str, list[str]]] = []
    for line in cover[lower.index("contents") + 1 : lower.index("bcas/critical asian studies")]:
        if match := _CONTENTS_ENTRY.fullmatch(line):
            titles.append((_words(match[1]), [match[2]]))
        elif titles:
            titles[-1][1].append(line)
    return [(author, _words(_CONTENTS_GENRE.sub("", " ".join(title)))) for author, title in titles]


def _starts_reading(lines: list[str], entry: tuple[str, str]) -> bool:
    author, title = entry
    for index, line in enumerate(lines[1:12], 1):
        if _words(line) == f"by {author}":
            return _words(_GENRE.sub("", " ".join(lines[:index]))) == title
    return False


def issue_article_pages(pages: tuple[tuple[str, ...], ...], source_name: str) -> range | None:
    """Return zero-based page positions only when both reading boundaries match."""
    hint = _ISSUE_NAME.fullmatch(Path(source_name).stem)
    if hint is None or not pages:
        return None
    contents = _contents(_lines(pages[0]))
    surname = _words(hint[1])
    matches = [
        index
        for index, (author, title) in enumerate(contents)
        if title and (author == surname or author.endswith(f" {surname}"))
    ]
    if len(contents) < 2 or len(matches) != 1:
        return None
    selected = matches[0]
    openings = [_lines(page)[:12] for page in pages]
    starts = [
        index for index, lines in enumerate(openings) if _starts_reading(lines, contents[selected])
    ]
    if len(starts) != 1:
        return None
    start = starts[0]
    for stop in range(start + 1, len(openings)):
        lines = openings[stop]
        if selected + 1 < len(contents):
            if _starts_reading(lines, contents[selected + 1]):
                return range(start, stop)
        elif (
            lines
            and _words(lines[0]) == "books to review"
            and "review copies have arrived at our office" in _words(" ".join(lines[1:5]))
        ):
            return range(start, stop)
    return None


def strip_issue_footer(lines: list[str]) -> list[str]:
    if lines and _FOOTER.fullmatch(lines[-1]):
        end = len(lines) - 1
        if end and lines[end - 1].isdecimal() and len(lines[end - 1]) <= 4:
            end -= 1
        return lines[:end]
    return lines
