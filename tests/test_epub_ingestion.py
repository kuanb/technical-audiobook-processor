from __future__ import annotations

import zipfile

import pytest

from audiobook.domain.models import FootnoteBlock, ParagraphBlock, TableBlock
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


def test_epub_spine_navigation_and_cross_chapter_references(tmp_path):
    path = tmp_path / "technical.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OPS/package.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "META-INF/encryption.xml",
            """<encryption><EncryptedData>
            <EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
            <CipherData><CipherReference URI="OPS/body.otf"/></CipherData>
            </EncryptedData></encryption>""",
        )
        archive.writestr("OPS/body.otf", b"obfuscated font")
        archive.writestr(
            "OPS/package.opf",
            """<package xmlns:dc="http://purl.org/dc/elements/1.1/"><metadata>
            <dc:title>Technical EPUB</dc:title><dc:language>en</dc:language></metadata>
            <manifest>
              <item id="nav" href="nav.xhtml" properties="nav"/>
              <item id="later" href="chapters/chapter%20two.xhtml"/>
              <item id="earlier" href="chapters/one.xhtml"/>
              <item id="aux" href="aux.xhtml"/>
              <item id="font" href="body.otf" media-type="font/otf"/>
            </manifest><spine>
              <itemref idref="earlier"/><itemref idref="aux" linear="no"/>
              <itemref idref="later"/>
            </spine></package>""",
        )
        archive.writestr(
            "OPS/nav.xhtml",
            """<html xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>
            <li><a href="chapters/chapter%20two.xhtml">Chapter two from the TOC</a></li>
            <li><a href="chapters/one.xhtml">Chapter one from the TOC</a></li>
            </ol></nav></body></html>""",
        )
        archive.writestr(
            "OPS/chapters/one.xhtml",
            """<html xmlns:epub="http://www.idpf.org/2007/ops"><body><section><h1>One</h1>
            <p id="intro">Flow is 4 km. See <a href="chapter%20two.xhtml#intro">analysis</a>
            in <a href="chapter%20two.xhtml">chapter two</a>, and <a href="missing.xhtml#fig">Figure X</a>.</p>
            <section><h2>Nested methods</h2>
            <p>Velocity is 2 m/s<a epub:type="noteref" href="#note">1</a>.</p>
            <table id="distance"><caption>Distance estimates</caption>
            <tr><th>Quantity</th><th>Value</th></tr><tr><th>Mean</th><td><p>5 km</p></td></tr>
            </table><aside epub:type="footnote" id="note"><p>Measured outside peak hours.</p></aside>
            </section></section></body></html>""",
        )
        archive.writestr(
            "OPS/chapters/chapter two.xhtml",
            '<html><body><p id="intro">Analysis preserves Δ.</p></body></html>',
        )
        archive.writestr("OPS/aux.xhtml", "<html><body><p>Outside the spine.</p></body></html>")

    publication = ingest_epub(path)
    first, second = publication.sections
    assert (first.id, second.id) == ("earlier", "later")
    assert (first.title, second.title) == ("One", "Chapter two from the TOC")
    assert [block.kind for block in first.blocks] == [
        "heading",
        "paragraph",
        "heading",
        "paragraph",
        "table",
        "footnote",
    ]
    paragraph, other = first.blocks[1], second.blocks[0]
    assert paragraph.source.element_id == other.source.element_id == "intro"
    assert paragraph.id != other.id
    assert paragraph.references[0].target_id == other.id
    assert paragraph.references[1].target_id == second.id
    assert other.text == "Analysis preserves Δ."
    table, note = first.blocks[-2:]
    assert isinstance(table, TableBlock) and isinstance(note, FootnoteBlock)
    assert table.caption == "Distance estimates"
    assert table.headers == (("Quantity", "Value"),)
    assert table.rows == (("Mean", "5 km"),)
    assert first.blocks[3].references[0].target_id == note.id
    assert note.text == "Measured outside peak hours."
    unresolved = [
        item for item in publication.diagnostics if item.code == "unresolved-cross-reference"
    ]
    assert len(unresolved) == 1 and "Figure X" in unresolved[0].message
    assert unresolved[0].source == paragraph.source


def test_epub_rejects_drm(tmp_path):
    path = tmp_path / "encrypted.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/encryption.xml",
            """<encryption><EncryptedData><EncryptionMethod Algorithm="unsupported"/>
            <CipherData><CipherReference URI="chapter.xhtml"/></CipherData>
            </EncryptedData></encryption>""",
        )
    with pytest.raises(EpubIngestionError, match="DRM or unsupported encrypted"):
        ingest_epub(path)
