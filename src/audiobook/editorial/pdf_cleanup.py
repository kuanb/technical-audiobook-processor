"""Local, line-aware cleanup of extracted PDF text for narration."""

from __future__ import annotations

import re
from collections import Counter

from audiobook.editorial.end_matter import trim_end_matter
from audiobook.editorial.pdf_issue import strip_issue_footer

OXFORD_NOTICE = "printed from oxford scholarship online"
OXFORD_DATE = re.compile(r"\bSubscriber:[^;\n]+;\s*date:\s*\d{1,2}\s+[A-Za-z]+\s+\d{4}\s*$", re.I)
OXFORD_BRANDS = {
    "university press scholarship online",
    "oxford scholarship online",
    "access brought to you by:",
}
PAGE_NUMBER = re.compile(r"Page \d+ of \d+", re.I)
VISUAL_LABEL = re.compile(r"((?:Table|Figure|Fig\.|Plot)\s+\d+(?:\.\d+)*)(?=\s|[:–—]|$)", re.I)
NUMERIC_CELL = re.compile(
    r"(?:[—–-]|[+−–-]?(?:[\d,]*\d(?:\.\d+)?|\.\d+)(?:[%a-z]|[–-]\d{2,4})?)", re.I
)
MARGIN_NUMBER = re.compile(r"^(?:\d{1,4}\s+)?(.*?)(?:\s+\d{1,4})?$")


def _oxford_body(lines: list[str], first_page: bool) -> list[str]:
    if len(lines) < 3 or not PAGE_NUMBER.fullmatch(lines[1]):
        return lines
    if not lines[2].lower().startswith(OXFORD_NOTICE):
        return lines
    for end in range(3, min(len(lines), 10) + 1):
        if OXFORD_DATE.search(" ".join(lines[2:end])):
            body = lines[end:]
            break
    else:
        return lines

    if first_page:
        marker = next(
            (i for i, line in enumerate(body[:20]) if line.casefold() == "abstract and keywords"),
            None,
        )
        if marker is not None and any(line.startswith("DOI:") for line in body[:marker]):
            body = body[marker + 1 :]

    body = [line for line in body if line.casefold() not in OXFORD_BRANDS]
    for index, line in enumerate(body):
        if not line.startswith("Keywords:"):
            continue
        # Drop the list only when its trailing words and the next heading are distinct.
        for end in range(index + 1, min(len(body), index + 9)):
            if re.fullmatch(r"[A-Z][\w‐-]*(?: [A-Z][\w‐-]*){1,7}", body[end]):
                if any("," in item for item in body[index:end]):
                    body = body[:index] + body[end:]
                break
        break
    return [re.sub(r"  +\(p\.\s*\d+\)$", "", line) for line in body]


def _numeric_row(line: str) -> bool:
    cells = line.split()
    if not 3 <= len(cells) <= 9:
        return False
    if all(NUMERIC_CELL.fullmatch(cell) for cell in cells[-3:]):
        return True
    return all(NUMERIC_CELL.fullmatch(cell) for cell in cells[-2:]) and all(
        "." in cell for cell in cells[-2:]
    )


def _visual_cue(label: str) -> str:
    if label.lower().startswith("fig."):
        label = "Figure " + label.split(maxsplit=1)[1]
    return f"See {label} in the source PDF."


def _visuals(lines: list[str]) -> list[str]:
    cleaned = []
    index = 0
    while index < len(lines):
        line = lines[index]
        label = VISUAL_LABEL.match(line)
        if label is None:
            cleaned.append(line)
            index += 1
            continue
        if label[1].lower().startswith("table "):
            # A caption plus consecutive numeric rows identifies a grid. Keep adjacent prose,
            # even when extraction puts it in the same paragraph as the table.
            end = index + 1
            while end < len(lines) and end <= index + 16:
                if _numeric_row(lines[end]):
                    break
                if len(lines[end]) > 80 or lines[end].endswith((".", "?", "!")):
                    break
                end += 1
            if end < len(lines) and _numeric_row(lines[end]):
                # PDF columns can wrap a short row label onto its own lines.
                rows = 1
                last_row = end
                for row in range(end + 1, len(lines)):
                    if _numeric_row(lines[row]):
                        rows += 1
                        last_row = row
                    elif (
                        row - last_row >= 4
                        or len(lines[row].split()) > 4
                        or lines[row].endswith((".", ":", "?", "!"))
                        or VISUAL_LABEL.match(lines[row])
                    ):
                        break
                if rows >= 2:
                    cleaned.append(_visual_cue(label[1]))
                    index = last_row + 1
                    continue
        elif index == 0:
            caption = line[label.end() :].strip()
            if not caption or caption.startswith((":", "—", "–")):
                line = f"{_visual_cue(label[1])} {caption.lstrip(':—– ')}".rstrip()
        cleaned.append(line)
        index += 1
    return cleaned


def _numbered_margin(lines: list[str]) -> tuple[str, int]:
    first = lines[0]
    match = MARGIN_NUMBER.fullmatch(first)
    if first.isdecimal() and len(first) <= 4 and len(lines) > 2:
        title, length = lines[1], 2
    elif len(lines) > 2 and lines[1].isdecimal() and len(lines[1]) <= 4:
        title, length = first, 2
    elif match and match[1] != first:
        title, length = match[1], 1
    else:
        return "", 0
    if 2 <= len(title.split()) <= 12 and not title.endswith((".", "?", "!", ":")):
        return title.casefold(), length
    return "", 0


def clean_pdf_pages(
    pages: tuple[tuple[str, ...], ...],
    *,
    article_pages: range | None = None,
) -> tuple[tuple[str, ...], ...]:
    """Clean each extracted paragraph in place, using empty strings for omissions."""
    paged_lines = tuple(
        tuple([line.strip() for line in raw.splitlines() if line.strip()] for raw in page)
        for page in pages
    )
    reading = (
        paged_lines
        if article_pages is None
        else paged_lines[article_pages.start : article_pages.stop]
    )
    margins = Counter(
        head
        for page in reading[1:]
        for head in {_numbered_margin(lines)[0] for lines in page if lines}
        if head
    )

    result = []
    for page_index, page in enumerate(paged_lines):
        if article_pages is not None and page_index not in article_pages:
            result.append([[] for _ in page])
            continue
        cleaned = []
        flat = " ".join(" ".join(line for lines in page for line in lines).casefold().split())
        jstor_cover = (
            page_index == 0
            and len(pages) > 1
            and "stable url:" in flat
            and "your use of the jstor archive indicates your acceptance" in flat
            and "are collaborating with jstor to digitize" in flat
        )
        for lines in page:
            if jstor_cover:
                lines = []
            elif lines:
                if article_pages is not None:
                    lines = strip_issue_footer(lines)
                if not lines:
                    cleaned.append([])
                    continue
                head, length = _numbered_margin(lines)
                if margins[head] >= 2:
                    lines = lines[length:]
                lines = _oxford_body(lines, page_index == 0)
                if (
                    page_index == 0
                    and lines
                    and lines[0].startswith("Back issues of BCAS")
                    and "CONTENTS" in lines[:8]
                ):
                    lines = lines[lines.index("CONTENTS") :]
                lines = _visuals(lines)
            cleaned.append(lines)
        result.append(cleaned)

    trim_end_matter(
        result if article_pages is None else result[article_pages.start : article_pages.stop]
    )
    return tuple(tuple(" ".join(" ".join(lines).split()) for lines in page) for page in result)
