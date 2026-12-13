from __future__ import annotations

import hashlib
import mimetypes
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from defusedxml import ElementTree as DefusedET

from audiobook.domain.models import (
    Asset,
    CrossReference,
    Diagnostic,
    FigureBlock,
    FootnoteBlock,
    HeadingBlock,
    ParagraphBlock,
    Publication,
    PublicationMetadata,
    Section,
    SourceLocator,
    TableBlock,
)

MAX_ENTRIES = 10_000
MAX_UNCOMPRESSED = 500 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"
FONT_OBFUSCATION = {"http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"}
FONT_SUFFIXES = {".otf", ".ttf", ".woff", ".woff2"}


class EpubIngestionError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(element: ET.Element | None) -> str:
    return "" if element is None else re.sub(r"\s+", " ", "".join(element.itertext())).strip()


def _stable(prefix: str, value: str) -> str:
    return f"{prefix}-{hashlib.sha256(value.encode()).hexdigest()[:16]}"


def _validate_archive(archive: zipfile.ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES:
        raise EpubIngestionError("EPUB contains too many ZIP entries")
    if sum(entry.file_size for entry in entries) > MAX_UNCOMPRESSED:
        raise EpubIngestionError("EPUB uncompressed size exceeds 500 MiB")
    names = set()
    for entry in entries:
        path = PurePosixPath(entry.filename)
        if path.is_absolute() or ".." in path.parts or "\\" in entry.filename:
            raise EpubIngestionError(f"Unsafe EPUB ZIP path: {entry.filename}")
        if entry.filename in names:
            raise EpubIngestionError(f"Duplicate EPUB ZIP path: {entry.filename}")
        if entry.flag_bits & 1:
            raise EpubIngestionError("EPUB contains encrypted ZIP resources")
        names.add(entry.filename)
    if "META-INF/encryption.xml" in names:
        encryption = _parse_xml(archive.read("META-INF/encryption.xml"))
        encrypted = [item for item in encryption.iter() if _local(item.tag) == "EncryptedData"]
        for item in encrypted:
            method = next(
                (child for child in item if _local(child.tag) == "EncryptionMethod"), None
            )
            uri = next(
                (
                    child.get("URI", "")
                    for child in item.iter()
                    if _local(child.tag) == "CipherReference"
                ),
                "",
            )
            if (
                method is None
                or method.get("Algorithm") not in FONT_OBFUSCATION
                or PurePosixPath(_resource_path("", uri)).suffix.lower() not in FONT_SUFFIXES
            ):
                raise EpubIngestionError("EPUB contains DRM or unsupported encrypted resources")


def _parse_xml(data: bytes) -> ET.Element:
    try:
        return DefusedET.fromstring(data)
    except Exception as exc:
        raise EpubIngestionError(f"Invalid EPUB XML/XHTML: {exc}") from exc


def _resource_path(document: str, href: str) -> str:
    target = urlsplit(href)
    relative = unquote(target.path)
    if target.scheme or target.netloc or relative.startswith("/") or "\\" in relative:
        raise EpubIngestionError(f"EPUB resource must refer to an archive member: {href}")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(document), relative))
    if path in {".", ".."} or path.startswith("../"):
        raise EpubIngestionError(f"EPUB resource escapes the archive: {href}")
    return path


def _read_xml(archive: zipfile.ZipFile, member: str) -> ET.Element:
    try:
        return _parse_xml(archive.read(member))
    except KeyError as exc:
        raise EpubIngestionError(f"EPUB archive member is missing: {member}") from exc


@contextmanager
def _open_archive(path: Path) -> Iterator[zipfile.ZipFile]:
    try:
        with zipfile.ZipFile(path) as archive:
            yield archive
    except (zipfile.BadZipFile, NotImplementedError) as exc:
        raise EpubIngestionError(f"Invalid EPUB archive: {exc}") from exc


def _block_id(document: str, anchor: str) -> str:
    return _stable("block", f"{document}#{anchor}")


def _block_elements(element: ET.Element) -> Iterator[ET.Element]:
    for child in element:
        tag = _local(child.tag)
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "img", "table", "figure"} or (
            tag == "aside"
            and {"footnote", "endnote"}.intersection(child.get(EPUB_TYPE, "").split())
        ):
            yield child
            if tag == "p":
                yield from (item for item in child.iter() if _local(item.tag) == "img")
        elif tag not in {"nav", "script", "style"}:
            yield from _block_elements(child)


def _references(
    element: ET.Element, document: str, section_ids: dict[str, str]
) -> tuple[CrossReference, ...]:
    references = []
    for link in element.iter():
        if _local(link.tag) != "a" or not (href := link.get("href")):
            continue
        parsed = urlsplit(href)
        if parsed.scheme or parsed.netloc:
            continue
        path = _resource_path(document, href) if parsed.path else document
        target = (
            _block_id(path, unquote(parsed.fragment))
            if parsed.fragment
            else section_ids.get(path, path)
        )
        references.append(
            CrossReference(
                target_id=target,
                reference_type=link.get(EPUB_TYPE, "link"),
                display_text=_text(link),
            )
        )
    return tuple(references)


def _navigation_titles(
    archive: zipfile.ZipFile, opf_path: str, manifest: dict[str, ET.Element]
) -> dict[str, str]:
    nav = next(
        (item for item in manifest.values() if "nav" in item.get("properties", "").split()),
        None,
    )
    if nav is None:
        return {}
    document = _resource_path(opf_path, nav.get("href", ""))
    root = _read_xml(archive, document)
    toc = next(
        (
            item
            for item in root.iter()
            if _local(item.tag) == "nav" and "toc" in item.get(EPUB_TYPE, "").split()
        ),
        None,
    )
    titles: dict[str, str] = {}
    for link in () if toc is None else toc.iter():
        if _local(link.tag) == "a" and (href := link.get("href")) and urlsplit(href).path:
            target = _resource_path(document, href)
            if text := _text(link):
                titles.setdefault(target, text)
    return titles


def read_epub_image(path: Path, href: str) -> tuple[bytes, str] | None:
    media_type = mimetypes.guess_type(href)[0]
    if media_type is None or not media_type.startswith("image/"):
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            entry = archive.getinfo(href)
            if entry.file_size <= MAX_IMAGE_BYTES and not entry.flag_bits & 1:
                return archive.read(entry), media_type
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    return None


def _source(filename: str, section_id: str, element_id: str | None, xpath: str) -> SourceLocator:
    return SourceLocator(
        source_file=filename,
        source_format="epub",
        section_id=section_id,
        element_id=element_id,
        xpath=xpath,
    )


def ingest_epub(path: Path) -> Publication:
    path = path.resolve()
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    diagnostics = [
        Diagnostic(
            severity="info",
            code="epub-asset-contained",
            message="EPUB assets remain immutable inside the retained source archive.",
        )
    ]
    with _open_archive(path) as archive:
        _validate_archive(archive)
        members = {item.filename: item for item in archive.infolist()}
        container = _read_xml(archive, "META-INF/container.xml")
        rootfile = next((item for item in container.iter() if _local(item.tag) == "rootfile"), None)
        if rootfile is None or not rootfile.get("full-path"):
            raise EpubIngestionError("EPUB container has no package rootfile")
        opf_path = _resource_path("", rootfile.get("full-path", ""))
        opf = _read_xml(archive, opf_path)
        metadata = next((item for item in opf if _local(item.tag) == "metadata"), None)
        metadata_items = list(metadata) if metadata is not None else []
        title = next(
            (_text(item) for item in metadata_items if _local(item.tag) == "title"), path.stem
        )
        authors = tuple(_text(item) for item in metadata_items if _local(item.tag) == "creator")
        language = next(
            (_text(item) for item in metadata_items if _local(item.tag) == "language"), None
        )
        identifier = next(
            (_text(item) for item in metadata_items if _local(item.tag) == "identifier"), None
        )
        manifest = {
            item.get("id", ""): item
            for item in opf.iter()
            if _local(item.tag) == "item" and item.get("id") and item.get("href")
        }
        spine_ids = [
            item.get("idref", "")
            for item in opf.iter()
            if _local(item.tag) == "itemref" and item.get("idref") and item.get("linear") != "no"
        ]
        if not spine_ids:
            raise EpubIngestionError("EPUB package has no primary reading order")
        spine = []
        section_ids = {}
        for item_id in spine_ids:
            item = manifest.get(item_id)
            if item is None:
                raise EpubIngestionError(f"EPUB spine item is absent from the manifest: {item_id}")
            href = _resource_path(opf_path, item.get("href", ""))
            if href in section_ids:
                raise EpubIngestionError("EPUB spine repeats a reading-order document")
            spine.append((item_id, href))
            section_ids[href] = (
                item_id
                if re.fullmatch(r"[A-Za-z0-9_-][\w.-]*", item_id)
                else _stable("section", href)
            )
        titles = _navigation_titles(archive, opf_path, manifest)
        sections = []
        for section_ordinal, (item_id, href) in enumerate(spine):
            root = _read_xml(archive, href)
            body = next((node for node in root.iter() if _local(node.tag) == "body"), root)
            section_id = section_ids[href]
            blocks = []
            title_text = ""
            for ordinal, node in enumerate(_block_elements(body)):
                tag = _local(node.tag)
                element_id = node.get("id")
                source = _source(path.name, section_id, element_id, f"{href}//{tag}[{ordinal + 1}]")
                block_id = (
                    _block_id(href, element_id)
                    if element_id
                    else _stable("block", f"{href}:{ordinal}")
                )
                raw_xml = ET.tostring(node, encoding="unicode")
                if tag.startswith("h"):
                    text = _text(node)
                    title_text = title_text or text
                    blocks.append(
                        HeadingBlock(
                            id=block_id,
                            ordinal=ordinal,
                            source=source,
                            raw_xml=raw_xml,
                            level=int(tag[1]),
                            text=text,
                        )
                    )
                elif tag == "p":
                    text = _text(node)
                    if text:
                        blocks.append(
                            ParagraphBlock(
                                id=block_id,
                                ordinal=ordinal,
                                source=source,
                                raw_xml=raw_xml,
                                text=text,
                                references=_references(node, href, section_ids),
                                presenter_role=(
                                    role
                                    if (role := node.get("data-audiobook-presenter"))
                                    in {
                                        "introduction",
                                        "context",
                                        "reflection",
                                        "transition",
                                        "closing",
                                    }
                                    else None
                                ),
                                presenter_next_id=node.get("data-audiobook-next"),
                            )
                        )
                elif tag in {"figure", "img"}:
                    image = (
                        node
                        if tag == "img"
                        else next(
                            (child for child in node.iter() if _local(child.tag) == "img"),
                            None,
                        )
                    )
                    caption = _text(
                        next((child for child in node if _local(child.tag) == "figcaption"), None)
                    )
                    alt = image.get("alt", "") if image is not None else ""
                    src = image.get("src", "") if image is not None else ""
                    asset = None
                    parsed_src = urlsplit(src)
                    if src and not parsed_src.scheme and not parsed_src.netloc:
                        asset_href = _resource_path(href, src)
                        retained = members.get(asset_href)
                        if retained and retained.file_size <= MAX_IMAGE_BYTES:
                            asset = Asset(
                                id=_stable("asset", asset_href),
                                original_href=asset_href,
                                media_type=mimetypes.guess_type(asset_href)[0],
                            )
                    if asset is None:
                        diagnostics.append(
                            Diagnostic(
                                severity="warning",
                                code="epub-figure-image-unavailable",
                                message="No supported local image is available for this figure.",
                                source=source,
                            )
                        )
                    blocks.append(
                        FigureBlock(
                            id=block_id,
                            ordinal=ordinal,
                            source=source,
                            raw_xml=raw_xml,
                            original_identifier=element_id
                            or (asset.original_href if asset else block_id),
                            label=alt or "Figure",
                            caption=caption or alt,
                            asset=asset,
                        )
                    )
                elif tag == "table":
                    headers = []
                    rows = []
                    for row in node.iter():
                        if _local(row.tag) != "tr":
                            continue
                        cells = [cell for cell in row if _local(cell.tag) in {"td", "th"}]
                        if not cells:
                            continue
                        destination = (
                            headers if all(_local(cell.tag) == "th" for cell in cells) else rows
                        )
                        destination.append(tuple(_text(cell) for cell in cells))
                    caption = _text(
                        next((child for child in node if _local(child.tag) == "caption"), None)
                    )
                    blocks.append(
                        TableBlock(
                            id=block_id,
                            ordinal=ordinal,
                            source=source,
                            raw_xml=raw_xml,
                            original_identifier=element_id or f"{href}#table-{ordinal}",
                            label="Table",
                            caption=caption,
                            headers=tuple(headers),
                            rows=tuple(rows),
                        )
                    )
                elif tag == "aside":
                    blocks.append(
                        FootnoteBlock(
                            id=block_id,
                            ordinal=ordinal,
                            source=source,
                            raw_xml=raw_xml,
                            original_identifier=element_id or block_id,
                            text=_text(node),
                        )
                    )
            sections.append(
                Section(
                    id=section_id,
                    original_identifier=item_id,
                    title=title_text or titles.get(href) or posixpath.basename(href),
                    level=1,
                    ordinal=section_ordinal,
                    source=_source(path.name, section_id, section_id, href),
                    blocks=tuple(blocks),
                )
            )
    targets = {*members, *(section.id for section in sections)}
    targets.update(block.id for section in sections for block in section.blocks)
    for section in sections:
        for block in section.blocks:
            if isinstance(block, ParagraphBlock):
                for reference in block.references:
                    if reference.target_id not in targets:
                        diagnostics.append(
                            Diagnostic(
                                severity="warning",
                                code="unresolved-cross-reference",
                                message=(
                                    f"{reference.display_text} points outside the extracted EPUB "
                                    f"reading order ({reference.target_id})."
                                ),
                                source=block.source,
                            )
                        )
    return Publication(
        id=_stable("publication", identifier or digest),
        source_sha256=digest,
        metadata=PublicationMetadata(title=title, authors=authors, language=language),
        source_path=str(path),
        sections=tuple(sections),
        diagnostics=tuple(diagnostics),
    )
