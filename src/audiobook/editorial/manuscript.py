from __future__ import annotations

import hashlib

from audiobook.domain.models import (
    CitationBlock,
    EditorialReplacement,
    EquationBlock,
    FigureBlock,
    FootnoteBlock,
    HeadingBlock,
    ManuscriptEntry,
    NarrationManuscript,
    ParagraphBlock,
    PseudocodeBlock,
    Publication,
    TableBlock,
)
from audiobook.editorial.manual import POLICY_VERSION, initial_replacement
from audiobook.providers.contracts import EditorialDetail, EditorialProvider, EditorialRequest


def _entry_id(block_id: str, entry_type: str) -> str:
    return f"entry-{hashlib.sha256(f'{block_id}:{entry_type}'.encode()).hexdigest()[:16]}"


def replacement_entry(replacement: EditorialReplacement) -> ManuscriptEntry:
    return ManuscriptEntry(
        id=_entry_id(replacement.source_block_id, "replacement"),
        entry_type="editorial_replacement",
        source_block_id=replacement.source_block_id,
        source_label=replacement.source_label,
        replacement_id=replacement.id,
        text=replacement.text,
    )


def _provider_replacement(
    block: FigureBlock | TableBlock | PseudocodeBlock | EquationBlock,
    provider: EditorialProvider,
    detail: EditorialDetail,
    surrounding_prose: str,
) -> EditorialReplacement:
    caption = getattr(block, "caption", "") or getattr(block, "text", "")
    label = block.label or (
        "Equation" if isinstance(block, EquationBlock) else block.original_identifier
    )
    request = EditorialRequest(
        request_id=f"editorial-{block.id}",
        source_block_id=block.id,
        source_label=label,
        source_text=caption,
        source_kind=block.kind,
        surrounding_prose=surrounding_prose,
        table_headers=block.headers if isinstance(block, TableBlock) else (),
        table_rows=block.rows if isinstance(block, TableBlock) else (),
        step_count=len(block.steps) if isinstance(block, PseudocodeBlock) else None,
        mathml=block.mathml if isinstance(block, EquationBlock) else None,
        visual_asset_path=(
            None
            if block.asset is None or block.asset.local_path is None
            else block.asset.local_path
        ),
        policy_version=POLICY_VERSION,
        detail=detail,
    )
    result = provider.describe(request)
    return EditorialReplacement(
        id=f"{result.provider_id}-{block.id}",
        source_block_id=block.id,
        source_label=label,
        text=result.narration,
        provenance="provider",
        author=f"{result.provider_id}:{result.model_id}",
        policy_version=POLICY_VERSION,
        evidence=result.evidence,
        uncertainty=result.uncertainty,
    )


def assemble_manuscript(
    publication: Publication,
    section_id: str,
    provider: EditorialProvider,
    *,
    detail: EditorialDetail = EditorialDetail.BALANCED,
) -> NarrationManuscript:
    section = publication.section(section_id)
    entries: list[ManuscriptEntry] = []
    replacements: list[EditorialReplacement] = []
    for index, block in enumerate(section.blocks):
        if isinstance(block, HeadingBlock):
            continue
        if isinstance(block, ParagraphBlock):
            entries.append(
                ManuscriptEntry(
                    id=_entry_id(block.id, "source"),
                    entry_type="presenter_prose" if block.presenter_role else "source_prose",
                    source_block_id=block.id,
                    text=block.text,
                    source_label=(
                        f"Presenter {block.presenter_role}" if block.presenter_role else None
                    ),
                    presenter_next_id=(
                        block.presenter_next_id if block.presenter_role == "transition" else None
                    ),
                )
            )
            continue
        if isinstance(block, (FigureBlock, TableBlock, PseudocodeBlock, EquationBlock)):
            replacement = (
                initial_replacement(block)
                if isinstance(block, (FigureBlock, TableBlock, PseudocodeBlock))
                else None
            )
            if replacement is None:
                before = next(
                    (
                        item.text
                        for item in reversed(section.blocks[:index])
                        if isinstance(item, ParagraphBlock)
                    ),
                    "",
                )
                after = next(
                    (
                        item.text
                        for item in section.blocks[index + 1 :]
                        if isinstance(item, ParagraphBlock)
                    ),
                    "",
                )
                surrounding = "\n\n".join(text for text in (before[-1000:], after[:1000]) if text)
                replacement = _provider_replacement(block, provider, detail, surrounding)
            replacements.append(replacement)
            entries.append(replacement_entry(replacement))
            continue
        if isinstance(block, FootnoteBlock):
            entries.append(
                ManuscriptEntry(
                    id=_entry_id(block.id, "footnote"),
                    entry_type="source_prose",
                    source_block_id=block.id,
                    source_label=block.label,
                    text=f"Note. {block.text}",
                )
            )
            continue
        if isinstance(block, CitationBlock):
            continue
    manuscript_id = (
        "manuscript-"
        + hashlib.sha256(f"{publication.id}:{section.id}:{POLICY_VERSION}".encode()).hexdigest()[
            :16
        ]
    )
    return NarrationManuscript(
        id=manuscript_id,
        publication_id=publication.id,
        section_id=section.id,
        title=section.title,
        entries=entries,
        replacements=replacements,
    )


def preserve_manuscript_edits(manuscript: NarrationManuscript, saved: NarrationManuscript) -> None:
    saved_entries = {entry.id: entry for entry in saved.entries}
    saved_replacements = {item.id: item for item in saved.replacements}
    replacement_positions = {item.id: index for index, item in enumerate(manuscript.replacements)}
    manuscript.created_at = saved.created_at
    for entry in manuscript.entries:
        previous = saved_entries.get(entry.id)
        if previous is None:
            continue
        if entry.replacement_id is None:
            # Manuscripts predating the edit flag stored edited prose directly in the entry.
            if previous.edited or (
                "edited" not in previous.model_fields_set and previous.text != entry.text
            ):
                entry.text = previous.text
                entry.edited = True
        else:
            replacement = saved_replacements.get(previous.replacement_id or "")
            if replacement and replacement.provenance == "user":
                manuscript.replacements[replacement_positions[entry.replacement_id]] = replacement
                entry.text = replacement.text
                entry.replacement_id = replacement.id
                entry.edited = True
