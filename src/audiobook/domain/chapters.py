from __future__ import annotations

from audiobook.domain.models import Section


def ordered_chapter_ids(original: tuple[str, ...], saved: tuple[str, ...]) -> tuple[str, ...]:
    available = set(original)
    return tuple(
        dict.fromkeys([*(chapter for chapter in saved if chapter in available), *original])
    )


def reorder_sections(
    sections: tuple[Section, ...], chapter_order: tuple[str, ...]
) -> tuple[Section, ...]:
    if not chapter_order:
        return sections

    groups: dict[str, list[Section]] = {}
    group: list[Section] = []
    for section in sections:
        if section.level == 1 or not groups:
            group = groups[section.id] = []
        group.append(section)

    chapter_ids = ordered_chapter_ids(tuple(groups), chapter_order)
    ordered = (section for chapter_id in chapter_ids for section in groups[chapter_id])
    return tuple(
        section.model_copy(update={"ordinal": index}) for index, section in enumerate(ordered)
    )
