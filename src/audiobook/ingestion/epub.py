from __future__ import annotations

import hashlib
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath

from defusedxml import ElementTree as DefusedET

from audiobook.domain.models import (
    Asset,
    Diagnostic,
    FigureBlock,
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
    for entry in entries:
        path = PurePosixPath(entry.filename)
        if path.is_absolute() or ".." in path.parts:
            raise EpubIngestionError(f"Unsafe EPUB ZIP path: {entry.filename}")


def _parse_xml(data: bytes) -> ET.Element:
    try:
        return DefusedET.fromstring(data)
    except Exception as exc:
        raise EpubIngestionError(f"Invalid EPUB XML/XHTML: {exc}") from exc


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
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with zipfile.ZipFile(path) as archive:
        _validate_archive(archive)
        container = _parse_xml(archive.read("META-INF/container.xml"))
        rootfile = next((item for item in container.iter() if _local(item.tag) == "rootfile"), None)
        if rootfile is None or not rootfile.get("full-path"):
            raise EpubIngestionError("EPUB container has no package rootfile")
        opf_path = rootfile.get("full-path", "")
        opf = _parse_xml(archive.read(opf_path))
        opf_dir = posixpath.dirname(opf_path)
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
            if _local(item.tag) == "itemref" and item.get("idref")
        ]
        sections = []
        for section_ordinal, item_id in enumerate(spine_ids):
            item = manifest.get(item_id)
            if item is None:
                continue
            href = posixpath.normpath(posixpath.join(opf_dir, item.get("href", "")))
            root = _parse_xml(archive.read(href))
            body = next((node for node in root.iter() if _local(node.tag) == "body"), root)
            section_id = item_id or _stable("section", href)
            blocks = []
            title_text = ""
            for ordinal, node in enumerate(
                item
                for item in body.iter()
                if _local(item.tag) in {"h1", "h2", "h3", "h4", "p", "img", "table"}
            ):
                tag = _local(node.tag)
                element_id = node.get("id")
                source = _source(path.name, section_id, element_id, f"{href}//{tag}[{ordinal + 1}]")
                if tag.startswith("h"):
                    text = _text(node)
                    title_text = title_text or text
                    blocks.append(
                        HeadingBlock(
                            id=element_id or _stable("heading", f"{href}:{ordinal}:{text}"),
                            ordinal=ordinal,
                            source=source,
                            raw_xml=ET.tostring(node, encoding="unicode"),
                            level=int(tag[1]),
                            text=text,
                        )
                    )
                elif tag == "p":
                    text = _text(node)
                    if text:
                        blocks.append(
                            ParagraphBlock(
                                id=element_id or _stable("paragraph", f"{href}:{ordinal}:{text}"),
                                ordinal=ordinal,
                                source=source,
                                raw_xml=ET.tostring(node, encoding="unicode"),
                                text=text,
                            )
                        )
                elif tag == "img":
                    src = node.get("src", "")
                    if src:
                        asset_href = posixpath.normpath(
                            posixpath.join(posixpath.dirname(href), src)
                        )
                        blocks.append(
                            FigureBlock(
                                id=element_id or _stable("figure", asset_href),
                                ordinal=ordinal,
                                source=source,
                                original_identifier=element_id or asset_href,
                                label=node.get("alt") or "Figure",
                                caption=node.get("alt", ""),
                                asset=Asset(
                                    id=_stable("asset", asset_href),
                                    original_href=asset_href,
                                    media_type=None,
                                ),
                            )
                        )
                elif tag == "table":
                    rows = tuple(
                        tuple(_text(cell) for cell in row if _local(cell.tag) in {"td", "th"})
                        for row in node.iter()
                        if _local(row.tag) == "tr"
                    )
                    blocks.append(
                        TableBlock(
                            id=element_id or _stable("table", f"{href}:{ordinal}"),
                            ordinal=ordinal,
                            source=source,
                            raw_xml=ET.tostring(node, encoding="unicode"),
                            original_identifier=element_id or f"{href}#table-{ordinal}",
                            label="Table",
                            caption="",
                            rows=rows,
                        )
                    )
            sections.append(
                Section(
                    id=section_id,
                    original_identifier=section_id,
                    title=title_text or posixpath.basename(href),
                    level=1,
                    ordinal=section_ordinal,
                    source=_source(path.name, section_id, section_id, href),
                    blocks=tuple(blocks),
                )
            )
    return Publication(
        id=_stable("publication", identifier or digest),
        source_sha256=digest,
        metadata=PublicationMetadata(title=title, authors=authors, language=language),
        source_path=str(path),
        sections=tuple(sections),
        diagnostics=(
            Diagnostic(
                severity="info",
                code="epub-asset-contained",
                message="EPUB assets remain immutable inside the retained source archive.",
            ),
        ),
    )
