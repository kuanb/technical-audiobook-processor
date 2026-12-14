from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1.0"


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SourceLocator(FrozenModel):
    source_file: str
    source_format: Literal["jats", "epub", "pdf"]
    section_id: str | None = None
    element_id: str | None = None
    xpath: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    source_url: str | None = None


class Asset(FrozenModel):
    id: str
    media_type: str | None = None
    original_href: str
    local_path: str | None = None
    sha256: str | None = None


class CrossReference(FrozenModel):
    target_id: str
    reference_type: str
    display_text: str


class InlineEquation(FrozenModel):
    id: str
    text: str
    mathml: str | None = None


class BlockBase(FrozenModel):
    id: str
    ordinal: int
    source: SourceLocator
    raw_xml: str | None = None


class HeadingBlock(BlockBase):
    kind: Literal["heading"] = "heading"
    level: int
    text: str


PresenterRole = Literal["introduction", "context", "reflection", "transition", "closing"]


class ParagraphBlock(BlockBase):
    kind: Literal["paragraph"] = "paragraph"
    text: str
    references: tuple[CrossReference, ...] = ()
    inline_equations: tuple[InlineEquation, ...] = ()
    presenter_role: PresenterRole | None = None
    presenter_next_id: str | None = None


class FigureBlock(BlockBase):
    kind: Literal["figure"] = "figure"
    original_identifier: str
    label: str
    caption: str
    asset: Asset | None = None


class TableBlock(BlockBase):
    kind: Literal["table"] = "table"
    original_identifier: str
    label: str
    caption: str
    headers: tuple[tuple[str, ...], ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()
    notes: tuple[str, ...] = ()
    asset: Asset | None = None


class EquationBlock(BlockBase):
    kind: Literal["equation"] = "equation"
    original_identifier: str
    label: str | None = None
    text: str
    mathml: str | None = None
    asset: Asset | None = None


class PseudocodeBlock(BlockBase):
    kind: Literal["pseudocode"] = "pseudocode"
    original_identifier: str
    label: str
    caption: str
    steps: tuple[str, ...]
    asset: Asset | None = None


class FootnoteBlock(BlockBase):
    kind: Literal["footnote"] = "footnote"
    original_identifier: str
    label: str | None = None
    text: str


class CitationBlock(BlockBase):
    kind: Literal["citation"] = "citation"
    original_identifier: str
    text: str


ContentBlock = Annotated[
    HeadingBlock
    | ParagraphBlock
    | FigureBlock
    | TableBlock
    | EquationBlock
    | PseudocodeBlock
    | FootnoteBlock
    | CitationBlock,
    Field(discriminator="kind"),
]


class Section(FrozenModel):
    id: str
    original_identifier: str
    title: str
    level: int
    ordinal: int
    parent_id: str | None = None
    source: SourceLocator
    blocks: tuple[ContentBlock, ...]


class PublicationMetadata(FrozenModel):
    title: str
    authors: tuple[str, ...] = ()
    doi: str | None = None
    publisher: str | None = None
    publication_date: str | None = None
    language: str | None = None


class Diagnostic(FrozenModel):
    severity: Literal["info", "warning", "error"]
    code: str
    message: str
    source: SourceLocator | None = None


class Publication(FrozenModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    id: str
    source_sha256: str
    metadata: PublicationMetadata
    source_path: str
    visual_reference_path: str | None = None
    sections: tuple[Section, ...]
    diagnostics: tuple[Diagnostic, ...] = ()
    imported_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def section(self, section_id: str) -> Section:
        for section in self.sections:
            if section.id == section_id or section.original_identifier == section_id:
                return section
        raise KeyError(f"Unknown section: {section_id}")

    def to_versioned_json(self) -> str:
        return self.model_dump_json(indent=2)

    @classmethod
    def from_versioned_json(cls, value: str) -> Publication:
        publication = cls.model_validate_json(value)
        if publication.schema_version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema version: {publication.schema_version}")
        return publication


class EditorialReplacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    source_block_id: str
    source_label: str
    text: str
    provenance: Literal["manual", "provider", "user"]
    author: str
    policy_version: str
    evidence: tuple[str, ...] = ()
    uncertainty: str | None = None


class ManuscriptEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    entry_type: Literal["source_prose", "editorial_replacement", "presenter_prose"]
    source_block_id: str
    text: str
    source_label: str | None = None
    replacement_id: str | None = None
    edited: bool = False
    presenter_next_id: str | None = None


class NarrationManuscript(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    id: str
    publication_id: str
    section_id: str
    title: str
    entries: list[ManuscriptEntry]
    replacements: list[EditorialReplacement]
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def text(self) -> str:
        return "\n\n".join(entry.text.strip() for entry in self.entries if entry.text.strip())


class SpeechChunk(FrozenModel):
    id: str
    ordinal: int
    manuscript_id: str
    entry_ids: tuple[str, ...]
    text: str
    text_sha256: str
    provider: str
    voice: str


class RenderedSection(FrozenModel):
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    publication_sha256: str
    manuscript: NarrationManuscript
    chunks: tuple[SpeechChunk, ...]
