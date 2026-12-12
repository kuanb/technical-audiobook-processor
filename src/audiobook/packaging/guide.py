from __future__ import annotations

import base64
import html
import mimetypes
import zipfile
from pathlib import Path

from audiobook.domain.models import (
    EquationBlock,
    FigureBlock,
    NarrationManuscript,
    PseudocodeBlock,
    Publication,
    RenderedSection,
    TableBlock,
)
from audiobook.packaging.m4b import ChapterTiming

GUIDE_STYLE = """
body{font:16px system-ui;margin:0 auto;max-width:980px;padding:36px;color:#242424}
article{border-top:1px solid #bbb;padding:23px 0} img{max-width:100%;height:auto}
table{border-collapse:collapse;width:100%;font-size:13px} td{border:1px solid #bbb;padding:6px}
.eyebrow{color:#58606a;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.08em}
small{display:block;color:#666;overflow-wrap:anywhere} audio{display:block;width:100%;margin:12px 0}
button{font:inherit;cursor:pointer} nav li{margin:8px 0}
"""


def _asset_source(path_value: str | None, fallback: str | None) -> str | None:
    if path_value:
        path = Path(path_value)
        if path.is_file():
            media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            encoded = base64.b64encode(path.read_bytes()).decode()
            return f"data:{media_type};base64,{encoded}"
    return fallback


def _epub_image(publication: Publication, href: str) -> str | None:
    media_type = mimetypes.guess_type(href)[0]
    if media_type is None or not media_type.startswith("image/"):
        return None
    try:
        with zipfile.ZipFile(publication.source_path) as archive:
            entry = archive.getinfo(href)
            if entry.file_size > 20 * 1024 * 1024:
                return None
            payload = base64.b64encode(archive.read(entry)).decode()
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    return f"data:{media_type};base64,{payload}"


def _table_html(block: TableBlock | PseudocodeBlock) -> str:
    if isinstance(block, PseudocodeBlock):
        return "<ol>" + "".join(f"<li>{html.escape(step)}</li>" for step in block.steps) + "</ol>"
    rows = [*block.headers, *block.rows]
    return (
        "<table>"
        + "".join(
            "<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in row) + "</tr>"
            for row in rows
        )
        + "</table>"
    )


def _reference_cards(
    publication: Publication,
    manuscript: NarrationManuscript,
    *,
    cues: dict[str, int] | None = None,
) -> str:
    section = publication.section(manuscript.section_id)
    replacements = {item.source_block_id: item for item in manuscript.replacements}
    entry_by_block = {
        entry.source_block_id: entry.id
        for entry in manuscript.entries
        if entry.entry_type == "editorial_replacement"
    }
    cards = []
    for block in section.blocks:
        if not isinstance(block, (FigureBlock, TableBlock, PseudocodeBlock, EquationBlock)):
            continue
        replacement = replacements.get(block.id)
        if replacement is None:
            continue
        cue = None if cues is None else cues.get(entry_by_block.get(block.id, ""))
        if cues is not None and cue is None:
            continue
        caption = block.text if isinstance(block, EquationBlock) else block.caption
        if isinstance(block, (FigureBlock, EquationBlock)):
            source = _asset_source(
                block.asset.local_path if block.asset else None,
                None,
            )
            if source is None and block.asset and block.source.source_format == "epub":
                source = _epub_image(publication, block.asset.original_href)
            if (
                source is None
                and block.asset
                and cues is None
                and block.source.source_format != "epub"
            ):
                source = block.asset.original_href
            original = (
                f'<img src="{html.escape(source)}" alt="{html.escape(caption)}">'
                if source
                else (
                    ""
                    if isinstance(block, EquationBlock)
                    else "<p>Original image unavailable in this export.</p>"
                )
            )
        else:
            original = _table_html(block)
        locator = block.source.xpath or block.source.source_file
        cue_button = "" if cue is None else _seek_button(cue, label="Play clip")
        cards.append(
            f"""<article><div class="eyebrow">{html.escape(block.label or block.original_identifier)}</div>
            <h2>{html.escape(caption)}</h2>{original}
            <h3>Narration replacement</h3><p>{html.escape(replacement.text)}</p>
            <small>{html.escape(block.original_identifier)} · {html.escape(locator)} · {html.escape(replacement.provenance)}</small>
            {cue_button}</article>"""
        )
    return "".join(cards)


def build_reference_guide(
    publication: Publication,
    manuscript: NarrationManuscript,
    output_path: Path,
) -> Path:
    content = f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <title>{html.escape(manuscript.title)} — visual references</title>
    <style>{GUIDE_STYLE}</style><body><h1>{html.escape(manuscript.title)}</h1>
    <p>Original structured visuals and their narration replacements.</p>
    {_reference_cards(publication, manuscript)}</body></html>"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path


def _seek_button(milliseconds: int, *, label: str) -> str:
    minutes, seconds = divmod(milliseconds // 1_000, 60)
    return f'<button type="button" data-seek="{milliseconds}">{label} at {minutes}:{seconds:02d}</button>'


def build_book_guide(
    publication: Publication,
    title: str,
    chapters: tuple[tuple[ChapterTiming, RenderedSection], ...],
    output_path: Path,
) -> None:
    navigation = []
    content = []
    for index, (timing, source) in enumerate(chapters, start=1):
        chapter_title = html.escape(timing.title)
        navigation.append(
            f'<li><a href="#chapter-{index}">{chapter_title}</a> {_seek_button(timing.start_ms, label="Play chapter")}</li>'
        )
        cues = {}
        for clip, chunk in zip(timing.clips, source.chunks, strict=True):
            for entry_id in chunk.entry_ids:
                cues.setdefault(entry_id, clip.start_ms)
        cards = _reference_cards(publication, source.manuscript, cues=cues)
        if cards:
            content.append(
                f'<section id="chapter-{index}"><h2>{chapter_title}</h2>{cards}</section>'
            )
        else:
            content.append(
                f'<section id="chapter-{index}"><h2>{chapter_title}</h2><p>No narrated figures or tables.</p></section>'
            )

    output_path.write_text(
        f"""<!doctype html><html lang="en"><meta charset="utf-8">
        <title>{html.escape(title)} — visual references</title>
        <style>{GUIDE_STYLE}</style><body><h1>{html.escape(title)}</h1>
        <audio id="book" controls preload="metadata" src="audiobook.m4b"></audio>
        <p><a href="audiobook.m4b">Open M4B</a> · <a href="chapters.json">Chapter timings</a></p>
        <nav aria-label="Chapters"><ol>{"".join(navigation)}</ol></nav>
        <p>Visual cues jump to the start of the rendered clip that contains the description.</p>
        {"".join(content)}
        <script>
        const book = document.getElementById("book");
        document.querySelectorAll("button[data-seek]").forEach(button => {{
          button.addEventListener("click", () => {{
            book.currentTime = Number(button.dataset.seek) / 1000;
            book.play().catch(() => book.focus());
          }});
        }});
        </script></body></html>""",
        encoding="utf-8",
    )
