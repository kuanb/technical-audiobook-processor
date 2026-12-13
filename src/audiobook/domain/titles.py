from __future__ import annotations

import re
from html import unescape

MAX_TITLE_LENGTH = 250
_XML_PREFIX = r"(?:[\w.-]+:)?"
_CITATION = re.compile(
    rf"<{_XML_PREFIX}(?:article-title|journal-title|contrib-group|person-group|ref-list)\b[^>]*>",
    re.IGNORECASE,
)
_ARTICLE_TITLE = re.compile(
    rf"<{_XML_PREFIX}article-title\b[^>]*>(.*?)</{_XML_PREFIX}article-title\s*>",
    re.IGNORECASE | re.DOTALL,
)
_INLINE_TAG = re.compile(
    rf"</?{_XML_PREFIX}(?:b|bold|br|em|i|italic|span|strong|sub|sup|title)\b(?:\s+[^<>]*?)?\s*/?>",
    re.IGNORECASE,
)
_PUBLISHER_SUFFIX = re.compile(
    r"\s+[-–—|]\s+(?:Oxford Scholarship(?: Online)?|Oxford Academic|JSTOR)$", re.IGNORECASE
)
_CHAPTER_MARKER = re.compile(
    r"chapter\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s*[:.]?",
    re.IGNORECASE,
)


def clean_source_title(value: str) -> str:
    title = unescape(value)
    citation = _CITATION.search(title)
    if citation:
        primary = title[: citation.start()]
        embedded = _ARTICLE_TITLE.search(title)
        title = (
            primary if _INLINE_TAG.sub("", primary).strip() else (embedded[1] if embedded else "")
        )
    title = " ".join(_INLINE_TAG.sub("", title).split())
    title = _PUBLISHER_SUFFIX.sub("", title).strip()
    if len(title) <= MAX_TITLE_LENGTH:
        return title
    return title[: MAX_TITLE_LENGTH - 1].rsplit(" ", 1)[0] + "…"


def pdf_reading_title(metadata: str | None, first_page: str, filename: str) -> str:
    title = clean_source_title(metadata or "")
    lines = first_page.splitlines()
    first_line = next((line.strip() for line in lines if line.strip()), "")
    if title and title.casefold() not in {"untitled", "document"}:
        # An Oxford PDF's running head may include an article omitted from its metadata.
        printed = clean_source_title(first_line)
        if printed.casefold() == f"the {title.casefold()}":
            return printed
        return title

    for index, line in enumerate(lines[:20]):
        if not _CHAPTER_MARKER.fullmatch(line.strip()):
            continue
        following = lines[index + 1 :]
        while following and not following[0].strip():
            following = following[1:]
        heading = []
        for candidate in following[:4]:
            candidate = candidate.strip()
            if not candidate or (heading and not heading[-1].isupper() and candidate.isupper()):
                proposed = clean_source_title(" ".join(heading))
                if 0 < len(proposed) <= 120:
                    return proposed
                break
            if len(candidate) > 75 or candidate.endswith((".", "!", "?")):
                break
            heading.append(candidate)

    fallback = filename.replace("_", " ")
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", fallback):
        fallback = fallback.replace("-", " ").capitalize()
    return clean_source_title(fallback) or "Untitled reading"
