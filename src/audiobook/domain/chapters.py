from __future__ import annotations

from audiobook.domain.models import ParagraphBlock, Section

MODULE_INTRODUCTION_ID = "presenter-introduction"
MODULE_CLOSING_ID = "presenter-closing"


def is_presenter_bookend(section: Section) -> bool:
    return section.id in {MODULE_INTRODUCTION_ID, MODULE_CLOSING_ID} and any(
        isinstance(block, ParagraphBlock) and block.presenter_role in {"introduction", "closing"}
        for block in section.blocks
    )


def reorderable_chapters(sections: tuple[Section, ...]) -> tuple[Section, ...]:
    return tuple(
        section for section in sections if section.level == 1 and not is_presenter_bookend(section)
    )


def ordered_chapter_ids(original: tuple[str, ...], saved: tuple[str, ...]) -> tuple[str, ...]:
    available = set(original)
    return tuple(
        dict.fromkeys([*(chapter for chapter in saved if chapter in available), *original])
    )


def reorder_sections(
    sections: tuple[Section, ...], chapter_order: tuple[str, ...]
) -> tuple[Section, ...]:
    bookends = {section.id for section in sections if is_presenter_bookend(section)}
    if not chapter_order and not bookends:
        return sections

    groups: dict[str, list[Section]] = {}
    group: list[Section] = []
    for section in sections:
        if section.level == 1 or not groups:
            group = groups[section.id] = []
        group.append(section)

    beginning = groups.pop(MODULE_INTRODUCTION_ID, []) if MODULE_INTRODUCTION_ID in bookends else []
    ending = groups.pop(MODULE_CLOSING_ID, []) if MODULE_CLOSING_ID in bookends else []
    chapter_ids = ordered_chapter_ids(tuple(groups), chapter_order)
    ordered = [
        *beginning,
        *(section for chapter_id in chapter_ids for section in groups[chapter_id]),
        *ending,
    ]
    return tuple(
        section.model_copy(update={"ordinal": index}) for index, section in enumerate(ordered)
    )
