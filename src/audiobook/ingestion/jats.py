from __future__ import annotations

import hashlib
import re
import ssl
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import certifi
from defusedxml import ElementTree as DefusedET

from audiobook.domain.models import (
    Asset,
    CitationBlock,
    CrossReference,
    Diagnostic,
    EquationBlock,
    FigureBlock,
    FootnoteBlock,
    HeadingBlock,
    InlineEquation,
    ParagraphBlock,
    PseudocodeBlock,
    Publication,
    PublicationMetadata,
    Section,
    SourceLocator,
    TableBlock,
)

XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
MATHML_NS = "http://www.w3.org/1998/Math/MathML"


class JatsIngestionError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return re.sub(r"\s+", " ", "".join(element.itertext())).strip()


def _child(element: ET.Element, name: str) -> ET.Element | None:
    return next((item for item in element if _local(item.tag) == name), None)


def _desc(element: ET.Element, name: str) -> list[ET.Element]:
    return [item for item in element.iter() if _local(item.tag) == name]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stable_id(prefix: str, *values: object) -> str:
    data = "\x1f".join(str(value) for value in values)
    return f"{prefix}-{hashlib.sha256(data.encode()).hexdigest()[:16]}"


def _raw(element: ET.Element) -> str:
    return ET.tostring(element, encoding="unicode")


def _locator(
    path: Path,
    section_id: str | None,
    element_id: str | None,
    xpath: str,
    doi: str | None,
) -> SourceLocator:
    return SourceLocator(
        source_file=path.name,
        source_format="jats",
        section_id=section_id,
        element_id=element_id,
        xpath=xpath,
        source_url=f"https://doi.org/{doi}" if doi else None,
    )


def _asset(element: ET.Element, doi: str | None) -> Asset | None:
    graphic = next((item for item in element.iter() if _local(item.tag) == "graphic"), None)
    if graphic is None:
        return None
    href = graphic.get(XLINK_HREF, "")
    if not href:
        return None
    remote = plos_asset_url(href) if href.startswith("info:doi/10.1371/") else href
    return Asset(
        id=graphic.get("id") or _stable_id("asset", href),
        media_type=graphic.get("mimetype"),
        original_href=remote,
    )


def plos_asset_url(href: str) -> str:
    return (
        "https://journals.plos.org/plosone/article/figure/image?size=large&id="
        + urllib.parse.quote(href, safe=":/.")
    )


def _math_text(formula: ET.Element) -> str:
    math = next((item for item in formula.iter() if item.tag.startswith(f"{{{MATHML_NS}}}")), None)
    return _text(math if math is not None else formula)


def _inline_equations(element: ET.Element) -> tuple[InlineEquation, ...]:
    equations = []
    for formula in _desc(element, "inline-formula"):
        math = next((item for item in formula.iter() if _local(item.tag) == "math"), None)
        equations.append(
            InlineEquation(
                id=formula.get("id") or _stable_id("equation", _math_text(formula)),
                text=_math_text(formula),
                mathml=_raw(math) if math is not None else None,
            )
        )
    return tuple(equations)


def _references(element: ET.Element) -> tuple[CrossReference, ...]:
    return tuple(
        CrossReference(
            target_id=xref.get("rid", "unresolved"),
            reference_type=xref.get("ref-type", "unknown"),
            display_text=_text(xref),
        )
        for xref in _desc(element, "xref")
    )


def _rows(table_wrap: ET.Element) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    table = next((item for item in table_wrap.iter() if _local(item.tag) == "table"), None)
    if table is None:
        return (), ()
    header_rows: list[tuple[str, ...]] = []
    body_rows: list[tuple[str, ...]] = []
    for row in (item for item in table.iter() if _local(item.tag) == "tr"):
        values = tuple(_text(cell) for cell in row if _local(cell.tag) in {"td", "th"})
        if not values:
            continue
        if any(_local(cell.tag) == "th" for cell in row):
            header_rows.append(values)
        else:
            body_rows.append(values)
    return tuple(header_rows), tuple(body_rows)


def _parse_blocks(
    section: ET.Element,
    path: Path,
    section_id: str,
    level: int,
    doi: str | None,
) -> tuple:
    blocks = []
    ordinal = 0
    for child in section:
        tag = _local(child.tag)
        if tag == "sec":
            continue
        if tag not in {"title", "p", "fig", "table-wrap", "disp-formula", "fn", "ref"}:
            continue
        element_id = child.get("id")
        xpath = f"//sec[@id='{section_id}']/{tag}[{ordinal + 1}]"
        source = _locator(path, section_id, element_id, xpath, doi)
        raw_xml = _raw(child)
        if tag == "title":
            blocks.append(
                HeadingBlock(
                    id=f"{section_id}-heading",
                    ordinal=ordinal,
                    source=source,
                    raw_xml=raw_xml,
                    level=level,
                    text=_text(child),
                )
            )
        elif tag == "p":
            text = _text(child)
            blocks.append(
                ParagraphBlock(
                    id=element_id or _stable_id("paragraph", section_id, ordinal, text),
                    ordinal=ordinal,
                    source=source,
                    raw_xml=raw_xml,
                    text=text,
                    references=_references(child),
                    inline_equations=_inline_equations(child),
                )
            )
        elif tag == "fig":
            original_id = element_id or _stable_id("figure", section_id, ordinal)
            blocks.append(
                FigureBlock(
                    id=original_id,
                    ordinal=ordinal,
                    source=source,
                    raw_xml=raw_xml,
                    original_identifier=original_id,
                    label=_text(_child(child, "label")) or original_id,
                    caption=_text(_child(child, "caption")),
                    asset=_asset(child, doi),
                )
            )
        elif tag == "table-wrap":
            original_id = element_id or _stable_id("table", section_id, ordinal)
            label = _text(_child(child, "label")) or original_id
            caption = _text(_child(child, "caption"))
            headers, rows = _rows(child)
            if "pseudo" in caption.lower() or "algorithm" in caption.lower():
                steps = tuple(" ".join(row).strip() for row in (*headers, *rows))
                blocks.append(
                    PseudocodeBlock(
                        id=original_id,
                        ordinal=ordinal,
                        source=source,
                        raw_xml=raw_xml,
                        original_identifier=original_id,
                        label=label,
                        caption=caption,
                        steps=steps,
                        asset=_asset(child, doi),
                    )
                )
            else:
                blocks.append(
                    TableBlock(
                        id=original_id,
                        ordinal=ordinal,
                        source=source,
                        raw_xml=raw_xml,
                        original_identifier=original_id,
                        label=label,
                        caption=caption,
                        headers=headers,
                        rows=rows,
                        asset=_asset(child, doi),
                    )
                )
        elif tag == "disp-formula":
            original_id = element_id or _stable_id("equation", section_id, ordinal)
            label_element = _child(child, "label")
            math = next((item for item in child.iter() if _local(item.tag) == "math"), None)
            blocks.append(
                EquationBlock(
                    id=original_id,
                    ordinal=ordinal,
                    source=source,
                    raw_xml=raw_xml,
                    original_identifier=original_id,
                    label=_text(label_element) or None,
                    text=_math_text(child),
                    mathml=_raw(math) if math is not None else None,
                    asset=_asset(child, doi),
                )
            )
        elif tag == "fn":
            original_id = element_id or _stable_id("footnote", section_id, ordinal)
            blocks.append(
                FootnoteBlock(
                    id=original_id,
                    ordinal=ordinal,
                    source=source,
                    raw_xml=raw_xml,
                    original_identifier=original_id,
                    label=_text(_child(child, "label")) or None,
                    text=_text(child),
                )
            )
        elif tag == "ref":
            original_id = element_id or _stable_id("citation", section_id, ordinal)
            blocks.append(
                CitationBlock(
                    id=original_id,
                    ordinal=ordinal,
                    source=source,
                    raw_xml=raw_xml,
                    original_identifier=original_id,
                    text=_text(child),
                )
            )
        ordinal += 1
    return tuple(blocks)


def ingest_jats(path: Path, *, visual_reference: Path | None = None) -> Publication:
    path = path.resolve()
    try:
        root = DefusedET.parse(path).getroot()
    except Exception as exc:
        raise JatsIngestionError(f"Could not parse JATS XML {path.name}: {exc}") from exc
    if _local(root.tag) != "article":
        raise JatsIngestionError("XML root is not a JATS article")

    doi_element = next(
        (item for item in _desc(root, "article-id") if item.get("pub-id-type") == "doi"),
        None,
    )
    doi = _text(doi_element) or None
    title = _text(next(iter(_desc(root, "article-title")), None))
    if not title:
        raise JatsIngestionError("JATS article has no title")
    authors = []
    for contrib in _desc(root, "contrib"):
        if contrib.get("contrib-type") != "author":
            continue
        surname = _text(next(iter(_desc(contrib, "surname")), None))
        given = _text(next(iter(_desc(contrib, "given-names")), None))
        name = " ".join(value for value in (given, surname) if value)
        if name:
            authors.append(name)
    publisher = _text(next(iter(_desc(root, "publisher-name")), None)) or None
    date = next(iter(_desc(root, "pub-date")), None)
    date_parts = (
        [] if date is None else [_text(_child(date, part)) for part in ("year", "month", "day")]
    )
    publication_date = "-".join(
        part.zfill(2) if index else part for index, part in enumerate(date_parts) if part
    )
    publication_id = doi.rsplit("/", 1)[-1] if doi else _stable_id("publication", title)

    body = next(iter(_desc(root, "body")), None)
    if body is None:
        raise JatsIngestionError("JATS article has no body")
    section_elements = [item for item in body.iter() if _local(item.tag) == "sec"]
    parents = {child: parent for parent in body.iter() for child in parent}
    sections = []
    for ordinal, element in enumerate(section_elements):
        original_id = element.get("id") or _stable_id(
            "section", ordinal, _text(_child(element, "title"))
        )
        depth = 1
        parent = parents.get(element)
        while parent is not None and parent is not body:
            if _local(parent.tag) == "sec":
                depth += 1
            parent = parents.get(parent)
        direct_parent = parents.get(element)
        parent_id = (
            direct_parent.get("id")
            if direct_parent is not None and _local(direct_parent.tag) == "sec"
            else None
        )
        title_text = _text(_child(element, "title")) or f"Untitled section {ordinal + 1}"
        sections.append(
            Section(
                id=original_id,
                original_identifier=original_id,
                title=title_text,
                level=depth,
                ordinal=ordinal,
                parent_id=parent_id,
                source=_locator(path, original_id, original_id, f"//sec[@id='{original_id}']", doi),
                blocks=_parse_blocks(element, path, original_id, depth, doi),
            )
        )

    ids = {block.id for section in sections for block in section.blocks}
    diagnostics = [
        Diagnostic(
            severity="info",
            code="jats-no-page-map",
            message=(
                "JATS preserves structural source locations but has no reliable PDF page map; "
                "the retained PDF is the visual page reference."
            ),
        )
    ]
    for section in sections:
        for block in section.blocks:
            if isinstance(block, ParagraphBlock):
                for reference in block.references:
                    if (
                        reference.reference_type in {"fig", "table", "disp-formula"}
                        and reference.target_id not in ids
                    ):
                        diagnostics.append(
                            Diagnostic(
                                severity="warning",
                                code="unresolved-cross-reference",
                                message=f"{reference.display_text} targets missing {reference.target_id}",
                                source=block.source,
                            )
                        )
    meta_counts = {
        _local(item.tag).replace("-count", ""): int(item.get("count", "0"))
        for item in root.iter()
        if _local(item.tag) in {"fig-count", "table-count"}
    }
    extracted_counts = {
        "fig": sum(
            isinstance(block, FigureBlock) for section in sections for block in section.blocks
        ),
        "table": sum(
            isinstance(block, (TableBlock, PseudocodeBlock))
            for section in sections
            for block in section.blocks
        ),
    }
    for kind, declared in meta_counts.items():
        actual = extracted_counts.get(kind, 0)
        if declared != actual:
            diagnostics.append(
                Diagnostic(
                    severity="warning",
                    code=f"{kind}-count-mismatch",
                    message=f"JATS declares {declared} {kind}s but exposes {actual} structured blocks.",
                )
            )

    return Publication(
        id=publication_id,
        source_sha256=_sha256(path),
        metadata=PublicationMetadata(
            title=title,
            authors=tuple(authors),
            doi=doi,
            publisher=publisher,
            publication_date=publication_date or None,
            language=root.get("{http://www.w3.org/XML/1998/namespace}lang"),
        ),
        source_path=str(path),
        visual_reference_path=str(visual_reference.resolve()) if visual_reference else None,
        sections=tuple(sections),
        diagnostics=tuple(diagnostics),
    )


def download_plos_asset(asset: Asset, destination: Path) -> Asset:
    parsed = urllib.parse.urlparse(asset.original_href)
    if parsed.hostname != "journals.plos.org" or not parsed.path.startswith(
        "/plosone/article/figure/image"
    ):
        raise JatsIngestionError(f"Refusing non-PLOS asset URL: {asset.original_href}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(asset.original_href, headers={"User-Agent": "audiobook/0.1"})
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(  # noqa: S310 - strict host allowlist above
        request, timeout=30, context=ssl_context
    ) as response:
        content = response.read(20 * 1024 * 1024 + 1)
    if len(content) > 20 * 1024 * 1024:
        raise JatsIngestionError(f"Asset exceeds 20 MiB: {asset.id}")
    destination.write_bytes(content)
    return asset.model_copy(
        update={"local_path": str(destination), "sha256": hashlib.sha256(content).hexdigest()}
    )
