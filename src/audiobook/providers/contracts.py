from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderCapabilities(ContractModel):
    provider_id: str
    models: tuple[str, ...]
    max_input_characters: int | None = None
    max_input_bytes: int | None = None
    max_sentence_bytes: int | None = None
    supports_images: bool = False
    supports_ssml: bool = False
    output_formats: tuple[str, ...] = ()
    local: bool


class CostEstimate(ContractModel):
    currency: Literal["USD"] = "USD"
    amount: float = Field(ge=0)
    estimated_units: int = Field(ge=0)
    unit_name: str
    uncertainty: str | None = None


class ProviderUsage(ContractModel):
    input_units: int = Field(default=0, ge=0)
    output_units: int = Field(default=0, ge=0)
    unit_name: str = "characters"
    cost_usd: float | None = Field(default=0, ge=0)


class EditorialDetail(StrEnum):
    CONCISE = "concise"
    BALANCED = "balanced"
    DETAILED = "detailed"


class EditorialRequest(ContractModel):
    request_id: str
    source_block_id: str
    source_label: str
    source_text: str
    source_kind: Literal["figure", "table", "pseudocode", "equation"] | None = None
    surrounding_prose: str = ""
    visual_asset_path: Path | None = None
    table_headers: tuple[tuple[str, ...], ...] = ()
    table_rows: tuple[tuple[str, ...], ...] = ()
    step_count: int | None = Field(default=None, ge=0)
    mathml: str | None = None
    policy_version: str
    detail: EditorialDetail = EditorialDetail.BALANCED


class EditorialResult(ContractModel):
    request_id: str
    narration: str
    evidence: tuple[str, ...] = ()
    uncertainty: str | None = None
    provider_id: str
    model_id: str
    usage: ProviderUsage


class DraftRequest(ContractModel):
    request_id: str
    brief: str
    source_label: str
    source_text: str


class DraftResult(ContractModel):
    paragraphs: tuple[str, ...]
    usage: ProviderUsage


class DraftProvider(Protocol):
    def estimate_cost(self, request: DraftRequest) -> CostEstimate: ...

    def draft(self, request: DraftRequest) -> DraftResult: ...


class LearningReading(ContractModel):
    id: str
    title: str
    author: str
    excerpt: str


class LearningModuleRequest(ContractModel):
    request_id: str
    title: str
    brief: str
    choose_order: bool
    readings: tuple[LearningReading, ...]


class LearningPresenterScript(ContractModel):
    reading_id: str
    context: str
    reflection: str
    transition: str


class LearningModuleScript(ContractModel):
    reading_order: tuple[str, ...]
    introduction: str
    presenter: tuple[LearningPresenterScript, ...]
    closing: str


class LearningModuleResult(ContractModel):
    script: LearningModuleScript
    usage: ProviderUsage


class LearningModuleProvider(Protocol):
    def estimate_learning_module(self, request: LearningModuleRequest) -> CostEstimate: ...

    def draft_learning_module(self, request: LearningModuleRequest) -> LearningModuleResult: ...


class SpeechRequest(ContractModel):
    request_id: str
    text: str
    output_path: Path
    voice: str
    locale: str = "en-US"
    speaking_rate: float = Field(default=1.0, gt=0, le=4)
    audio_format: Literal["wav"] = "wav"


class SpeechResult(ContractModel):
    request_id: str
    audio_path: Path
    duration_seconds: float
    provider_id: str
    model_id: str
    usage: ProviderUsage


class VerificationRequest(ContractModel):
    request_id: str
    audio_path: Path
    expected_text: str
    language: str = "en"


class TranscriptResult(ContractModel):
    request_id: str
    transcript: str
    confidence: float | None = None
    provider_id: str
    model_id: str
    usage: ProviderUsage


class ProviderErrorCode(StrEnum):
    TRANSIENT = "transient"
    RATE_LIMITED = "rate_limited"
    INVALID_REQUEST = "invalid_request"
    INPUT_TOO_LONG = "input_too_long"
    PERMANENT = "permanent"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNAVAILABLE = "unavailable"


class ProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: ProviderErrorCode,
        provider_id: str,
        retryable: bool = False,
        http_status: int | None = None,
        reason: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.provider_id = provider_id
        self.retryable = retryable
        self.http_status = http_status
        self.reason = reason
        self.request_id = request_id


@runtime_checkable
class EditorialProvider(Protocol):
    @property
    def capabilities(self) -> ProviderCapabilities: ...

    def estimate_cost(self, request: EditorialRequest) -> CostEstimate: ...

    def describe(self, request: EditorialRequest) -> EditorialResult: ...


@runtime_checkable
class SpeechProvider(Protocol):
    @property
    def capabilities(self) -> ProviderCapabilities: ...

    def estimate_cost(self, request: SpeechRequest) -> CostEstimate: ...

    def synthesize(self, request: SpeechRequest) -> SpeechResult: ...


@runtime_checkable
class SpeechVerifier(Protocol):
    @property
    def capabilities(self) -> ProviderCapabilities: ...

    def estimate_cost(self, request: VerificationRequest) -> CostEstimate: ...

    def transcribe(self, request: VerificationRequest) -> TranscriptResult: ...
