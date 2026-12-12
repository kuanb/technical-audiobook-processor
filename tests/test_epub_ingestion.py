from __future__ import annotations

import zipfile

import pytest

from audiobook.domain.models import ParagraphBlock
from audiobook.ingestion.epub import EpubIngestionError, ingest_epub


def test_epub_follows_spine_and_preserves_prose(tmp_path):
    path = tmp_path / "sample.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            """<container><rootfiles><rootfile full-path="OPS/package.opf"/></rootfiles></container>""",
        )
        archive.writestr(
            "OPS/package.opf",
            """<package xmlns:dc="http://purl.org/dc/elements/1.1/"><metadata>
            <dc:title>Example EPUB</dc:title><dc:creator>A. Author</dc:creator>
            </metadata><manifest><item id="c1" href="chapter.xhtml" media-type="application/xhtml+xml"/>
            </manifest><spine><itemref idref="c1"/></spine></package>""",
        )
        archive.writestr(
            "OPS/chapter.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>One</h1>
            <p id="p1">Immutable chapter prose.</p></body></html>""",
        )
    publication = ingest_epub(path)
    paragraph = next(
        block for block in publication.sections[0].blocks if isinstance(block, ParagraphBlock)
    )
    assert publication.metadata.title == "Example EPUB"
    assert paragraph.text == "Immutable chapter prose."


def test_epub_rejects_unsafe_zip_paths(tmp_path):
    path = tmp_path / "unsafe.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("../escape", "no")
    with pytest.raises(EpubIngestionError, match="Unsafe EPUB ZIP path"):
        ingest_epub(path)
