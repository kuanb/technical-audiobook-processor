from __future__ import annotations

import base64
import html
import mimetypes
from pathlib import Path

from audiobook.domain.models import (
    FigureBlock,
    NarrationManuscript,
    PseudocodeBlock,
    Publication,
    TableBlock,
)


def _asset_source(path_value: str | None, fallback: str | None) -> str | None:
    if path_value:
        path = Path(path_value)
        if path.is_file():
            media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            encoded = base64.b64encode(path.read_bytes()).decode()
            return f"data:{media_type};base64,{encoded}"
    return fallback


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


def build_reference_guide(
    publication: Publication,
    manuscript: NarrationManuscript,
    output_path: Path,
) -> Path:
    section = publication.section(manuscript.section_id)
    replacements = {item.source_block_id: item for item in manuscript.replacements}
    cards = []
    for block in section.blocks:
        if not isinstance(block, (FigureBlock, TableBlock, PseudocodeBlock)):
            continue
        replacement = replacements.get(block.id)
        if replacement is None:
            continue
        original = ""
        if isinstance(block, FigureBlock):
            source = _asset_source(
                block.asset.local_path if block.asset else None,
                block.asset.original_href if block.asset else None,
            )
            original = (
                f'<img src="{html.escape(source)}" alt="{html.escape(block.caption)}">'
                if source
                else ""
            )
        else:
            original = _table_html(block)
        cards.append(
            f"""<article><div class="eyebrow">{html.escape(block.label)}</div>
            <h2>{html.escape(block.caption)}</h2>{original}
            <h3>Narration replacement</h3><p>{html.escape(replacement.text)}</p>
            <small>Source ID: {html.escape(block.original_identifier)} · {html.escape(replacement.provenance)}</small></article>"""
        )
    content = f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <title>{html.escape(manuscript.title)} — visual references</title>
    <style>body{{font:16px system-ui;margin:0 auto;max-width:980px;padding:40px;color:#242424}}
    article{{border-top:1px solid #bbb;padding:28px 0}}img{{max-width:100%;height:auto}}
    table{{border-collapse:collapse;width:100%;font-size:13px}}td{{border:1px solid #bbb;padding:6px}}
    .eyebrow{{color:#58606a;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.08em}}
    small{{color:#666}}</style><body><h1>{html.escape(manuscript.title)}</h1>
    <p>Original structured visuals and their narration replacements.</p>{"".join(cards)}</body></html>"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path
