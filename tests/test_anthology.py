from datetime import date
from xml.etree import ElementTree
from zipfile import ZIP_STORED, ZipFile

from audiobook.ingestion.epub import ingest_epub
from audiobook.packaging.anthology import (
    AnthologyManifest,
    Reading,
    ReadingPart,
    build_anthology_epub,
)


def test_anthology_has_reproducible_bytes_ordered_readings_and_separate_source_notes(tmp_path):
    shared = {
        "author": "A. Writer",
        "date": "1992",
        "source_url": "https://example.org/reading",
        "access": "Publisher abstract",
        "coverage": "Complete abstract",
        "rights": "Original summary for listening",
    }
    first = Reading(
        **shared,
        id="first",
        title="Evidence & context",
        mode="summary",
        parts=(
            ReadingPart(heading="One", paragraphs=("A < B.",)),
            ReadingPart(heading="Two", paragraphs=("The test preserves Δ.",)),
        ),
    )
    second = Reading(
        **shared,
        id="second",
        title="Second reading",
        mode="summary",
        parts=(ReadingPart(paragraphs=("Second reading prose.",)),),
    )
    unavailable = Reading(**shared, id="missing", title="Missing reading", mode="unavailable")
    manifest = AnthologyManifest(
        id="fixture",
        title="Fixture anthology",
        editor="Test editor",
        edition_date=date(2026, 12, 12),
        description="A fixture for the archive and narration.",
        readings=(first, second, unavailable),
    )
    path = build_anthology_epub(manifest, tmp_path / "first.epub")
    rebuilt = build_anthology_epub(manifest, tmp_path / "second.epub")
    assert path.read_bytes() == rebuilt.read_bytes()
    with ZipFile(path) as archive:
        mimetype = archive.infolist()[0]
        assert mimetype.filename == "mimetype" and mimetype.compress_type == ZIP_STORED
        assert archive.read(mimetype) == b"application/epub+zip"
        nav = ElementTree.fromstring(archive.read("EPUB/contents.xhtml"))
        links = [a.get("href") for a in nav.findall(".//{http://www.w3.org/1999/xhtml}a")]
        assert links == [
            "first.xhtml",
            "first.xhtml#part-1",
            "first.xhtml#part-2",
            "second.xhtml",
            "source-notes.xhtml",
        ]
        assert b"Missing reading" in archive.read("EPUB/source-notes.xhtml")
    publication = ingest_epub(path)
    assert [section.id for section in publication.sections] == ["first", "second"]
    assert [
        block.text for block in publication.sections[0].blocks if block.kind == "paragraph"
    ] == [
        "A < B.",
        "The test preserves Δ.",
    ]
    assert publication.metadata.authors == ("Test editor",)
