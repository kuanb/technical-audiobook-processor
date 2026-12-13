from audiobook.domain.chapters import reorder_sections
from audiobook.domain.models import Section, SourceLocator


def test_moving_chapters_keeps_each_subsection_with_its_parent():
    titles = [
        ("chapter-a", 1, None),
        ("nested-a", 2, "chapter-a"),
        ("chapter-b", 1, None),
        ("nested-b", 2, "chapter-b"),
    ]
    sections = tuple(
        Section(
            id=section_id,
            original_identifier=section_id,
            title=section_id,
            level=level,
            ordinal=ordinal,
            parent_id=parent_id,
            source=SourceLocator(source_file="book.epub", source_format="epub"),
            blocks=(),
        )
        for ordinal, (section_id, level, parent_id) in enumerate(titles)
    )
    ordered = reorder_sections(sections, ("chapter-b", "chapter-a"))
    assert [(s.id, s.ordinal, s.parent_id) for s in ordered] == [
        ("chapter-b", 0, None),
        ("nested-b", 1, "chapter-b"),
        ("chapter-a", 2, None),
        ("nested-a", 3, "chapter-a"),
    ]
