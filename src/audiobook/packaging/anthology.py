from __future__ import annotations

import hashlib
from datetime import date
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)

from audiobook.domain.models import PresenterRole

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReadingPart(ManifestModel):
    heading: Text | None = None
    source_url: HttpUrl | None = None
    paragraphs: tuple[Text, ...] = Field(min_length=1)
    presenter_role: PresenterRole | None = None
    presenter_next_id: Slug | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        # Preserve the manifest format and EPUB identity of ordinary readings.
        data = handler(self)
        for field in ("presenter_role", "presenter_next_id"):
            if data.get(field) is None:
                data.pop(field, None)
        return data


class Reading(ManifestModel):
    id: Slug
    title: Text
    author: Text
    date: Text
    source_url: HttpUrl | None = None
    access: Text
    coverage: Text
    rights: Text
    mode: Literal["summary", "full-text", "unavailable"]
    evidence_file: Text | None = None
    evidence_sha256: Sha256 | None = None
    parts: tuple[ReadingPart, ...] = ()

    @model_validator(mode="after")
    def validate_narration(self) -> Reading:
        if bool(self.parts) != (self.mode != "unavailable"):
            raise ValueError(
                "An available reading needs narration and an unavailable reading has none"
            )
        if (self.evidence_file is None) != (self.evidence_sha256 is None):
            raise ValueError("An evidence filename and checksum must be provided together")
        return self


class AnthologyManifest(ManifestModel):
    id: Slug
    title: Text
    editor: Text
    language: Text = "en"
    edition_date: date
    description: Text
    readings: tuple[Reading, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_readings(self) -> AnthologyManifest:
        ids = {reading.id for reading in self.readings}
        if len(ids) != len(self.readings) or ids & {"contents", "source-notes"}:
            raise ValueError("Reading IDs must be unique and cannot use reserved EPUB item IDs")
        if not any(reading.parts for reading in self.readings):
            raise ValueError("The anthology needs at least one included reading")
        return self


EPUB_TYPE = "application/epub+zip"
CONTAINER = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def _xhtml(title: str, language: str, body: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"
      lang="{escape(language)}" xml:lang="{escape(language)}">
  <head><title>{escape(title)}</title><meta charset="utf-8"/></head>
  <body>{body}</body>
</html>"""


def _paragraphs(lines: tuple[str, ...]) -> str:
    return "\n".join(f"<p>{escape(line)}</p>" for line in lines)


def _link(url: str, label: str) -> str:
    return f'<a href="{escape(url)}">{escape(label)}</a>'


def _part_paragraphs(part: ReadingPart) -> str:
    if part.presenter_role is None:
        return _paragraphs(part.paragraphs)
    role = f' data-audiobook-presenter="{part.presenter_role}"'
    next_id = f' data-audiobook-next="{part.presenter_next_id}"' if part.presenter_next_id else ""
    return "\n".join(f"<p{role}{next_id}>{escape(line)}</p>" for line in part.paragraphs)


def _reading_content(reading: Reading, language: str) -> str:
    sections = []
    for index, part in enumerate(reading.parts, start=1):
        heading = f"<h2>{escape(part.heading)}</h2>" if part.heading else ""
        sections.append(f'<section id="part-{index}">{heading}{_part_paragraphs(part)}</section>')
    if reading.mode == "summary":
        label = "Original summary"
    elif all(part.presenter_role for part in reading.parts):
        label = "Presenter draft"
    else:
        label = "Authorized full text"
    body = f"""<main><h1>{escape(reading.title)}</h1>
    <div>{label} · {escape(reading.author)}</div>
    {"".join(sections)}
    <nav aria-label="Sources">{_link(f"source-notes.xhtml#{reading.id}", "Source and access notes")}</nav>
    </main>"""
    return _xhtml(reading.title, language, body)


def _navigation(readings: tuple[Reading, ...], language: str) -> str:
    links = []
    for reading in readings:
        filename = reading.id + ".xhtml"
        parts = "".join(
            f"<li>{_link(f'{filename}#part-{index}', part.heading)}</li>"
            for index, part in enumerate(reading.parts, start=1)
            if part.heading
        )
        nested = f"<ol>{parts}</ol>" if parts else ""
        links.append(f"<li>{_link(filename, reading.title)}{nested}</li>")
    links.append(f"<li>{_link('source-notes.xhtml', 'Source notes')}</li>")
    return _xhtml(
        "Contents",
        language,
        f'<nav epub:type="toc" id="toc"><h1>Contents</h1><ol>{"".join(links)}</ol></nav>',
    )


def _source_notes(manifest: AnthologyManifest) -> str:
    notes = []
    for reading in manifest.readings:
        parts = "".join(
            f"<li>{_link(str(part.source_url), part.heading or 'Supporting source')}</li>"
            for part in reading.parts
            if part.source_url
        )
        citations = f"<ol>{parts}</ol>" if parts else ""
        canonical = (
            f"<p>{_link(str(reading.source_url), 'Canonical source')}</p>"
            if reading.source_url
            else ""
        )
        notes.append(
            f"""<section id="{reading.id}"><h2>{escape(reading.title)}</h2>
            <p>{escape(reading.author)} · {escape(reading.date)} · {escape(reading.mode)}</p>
            {canonical}
            {_paragraphs((reading.access, reading.coverage, reading.rights))}
            {citations}</section>"""
        )
    return _xhtml(
        "Source notes",
        manifest.language,
        f"<h1>Source notes</h1><p>{escape(manifest.description)}</p>{''.join(notes)}",
    )


def _package(manifest: AnthologyManifest, readings: tuple[Reading, ...], identifier: str) -> str:
    items = "".join(
        f'<item id="{r.id}" href="{r.id}.xhtml" media-type="application/xhtml+xml"/>'
        for r in readings
    )
    spine = "".join(f'<itemref idref="{r.id}"/>' for r in readings)
    contributors = "".join(
        f"<dc:contributor>{escape(author)}</dc:contributor>"
        for author in dict.fromkeys(reading.author for reading in readings)
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="edition">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="edition">{identifier}</dc:identifier>
    <dc:title>{escape(manifest.title)}</dc:title>
    <dc:creator>{escape(manifest.editor)}</dc:creator>
    <dc:language>{escape(manifest.language)}</dc:language>
    <dc:description>{escape(manifest.description)}</dc:description>
    {contributors}
    <meta property="dcterms:modified">{manifest.edition_date}T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="contents" href="contents.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="source-notes" href="source-notes.xhtml" media-type="application/xhtml+xml"/>
    {items}
  </manifest>
  <spine>{spine}<itemref idref="source-notes" linear="no"/></spine>
</package>"""


def build_anthology_epub(manifest: AnthologyManifest, output: Path) -> Path:
    """Write deterministic EPUB 3 bytes for a manifest of reviewed narration."""
    readings = tuple(reading for reading in manifest.readings if reading.parts)
    version = hashlib.sha256(manifest.model_dump_json().encode()).hexdigest()[:20]
    identifier = f"urn:audiobook:anthology:{manifest.id}:{version}"
    files = {
        "META-INF/container.xml": CONTAINER,
        "EPUB/package.opf": _package(manifest, readings, identifier),
        "EPUB/contents.xhtml": _navigation(readings, manifest.language),
        "EPUB/source-notes.xhtml": _source_notes(manifest),
        **{
            f"EPUB/{reading.id}.xhtml": _reading_content(reading, manifest.language)
            for reading in readings
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            with ZipFile(temporary, "w") as archive:
                archive.writestr(ZipInfo("mimetype"), EPUB_TYPE)
                for name, content in files.items():
                    archive.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)
            temporary.close()
            path.replace(output)
        finally:
            path.unlink(missing_ok=True)
    return output
