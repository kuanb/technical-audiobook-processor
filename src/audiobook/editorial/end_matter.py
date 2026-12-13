"""Identify explicitly titled reference material at the end of a source."""

import re

from audiobook.domain.models import Section

END_MATTER = {
    "bibliography",
    "further reading",
    "glossary",
    "list of references",
    "list of sources",
    "references",
    "sources",
    "works cited",
}

LIST_ENTRY = re.compile(
    r"^(?:\[\d+\]|\d+[.)]|[-•*]\s|[^.!?]{1,42}:\s)"
    r"|^[A-Z][\w’'-]+, [^.!?]{0,60}\b(?:18|19|20)\d{2}[a-z]?[.,)]"
    r"|\b(?:doi:|https?://)",
    re.I,
)


def end_matter_heading(text: str) -> bool:
    return text.strip(" #:\t").casefold() in END_MATTER


def has_reference_entries(lines: list[str]) -> bool:
    samples = [line for line in lines if line.strip()][:12]
    return sum(bool(LIST_ENTRY.search(line)) for line in samples) >= 2


def terminal_section_ids(sections: tuple[Section, ...]) -> set[str]:
    # Structured EPUBs and JATS identify the headings explicitly. Restrict
    # omission to the tail so a chapter about its sources stays in the book.
    tail = sections[len(sections) * 3 // 4 :]
    result = set()
    level = None
    for section in tail:
        if level is not None and section.level <= level:
            level = None
        if not section.original_identifier.startswith("reading-") and end_matter_heading(
            section.title
        ):
            level = section.level
        if level is not None:
            result.add(section.id)
    return result


def trim_end_matter(pages: list[list[list[str]]]) -> None:
    trailing = [
        (page, i, lines)
        for page, passages in enumerate(pages)
        if page >= len(pages) * 3 // 4
        for i, lines in enumerate(passages)
    ]
    for offset, (_, _, lines) in enumerate(trailing):
        for index, line in enumerate(lines):
            if not end_matter_heading(line):
                continue
            following = lines[index + 1 :] + [
                line for _, _, passage in trailing[offset + 1 :] for line in passage
            ]
            if has_reference_entries(following):
                del lines[index:]
                for page, part, _ in trailing[offset + 1 :]:
                    pages[page][part] = []
                return
