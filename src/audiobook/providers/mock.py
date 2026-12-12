from __future__ import annotations

import math
import struct
import wave

from audiobook.providers.contracts import (
    CostEstimate,
    EditorialRequest,
    EditorialResult,
    ProviderCapabilities,
    ProviderUsage,
    SpeechRequest,
    SpeechResult,
    TranscriptResult,
    VerificationRequest,
)


class MockEditorialProvider:
    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_id="mock",
            models=("deterministic-v1",),
            max_input_characters=100_000,
            supports_images=True,
            local=True,
        )

    def estimate_cost(self, request: EditorialRequest) -> CostEstimate:
        return CostEstimate(
            amount=0, estimated_units=len(request.source_text), unit_name="characters"
        )

    def describe(self, request: EditorialRequest) -> EditorialResult:
        narration = (
            f"{request.source_label}. This offline test description is derived from the retained "
            f"source caption: {request.source_text.strip()}"
        )
        return EditorialResult(
            request_id=request.request_id,
            narration=narration,
            evidence=(request.source_block_id,),
            provider_id="mock",
            model_id="deterministic-v1",
            usage=ProviderUsage(input_units=len(request.source_text)),
        )


class MockSpeechProvider:
    sample_rate = 22_050

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_id="mock",
            models=("tone-v1",),
            max_input_characters=5_000,
            output_formats=("wav",),
            local=True,
        )

    def estimate_cost(self, request: SpeechRequest) -> CostEstimate:
        return CostEstimate(amount=0, estimated_units=len(request.text), unit_name="characters")

    def synthesize(self, request: SpeechRequest) -> SpeechResult:
        duration = max(0.25, min(1.5, len(request.text) / 400))
        frames = int(duration * self.sample_rate)
        request.output_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(request.output_path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(self.sample_rate)
            for index in range(frames):
                envelope = min(1.0, index / 200, (frames - index) / 200)
                value = int(
                    1600 * envelope * math.sin(2 * math.pi * 220 * index / self.sample_rate)
                )
                output.writeframesraw(struct.pack("<h", value))
        return SpeechResult(
            request_id=request.request_id,
            audio_path=request.output_path,
            duration_seconds=duration,
            provider_id="mock",
            model_id="tone-v1",
            usage=ProviderUsage(input_units=len(request.text)),
        )


class MockSpeechVerifier:
    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(provider_id="mock", models=("echo-v1",), local=True)

    def estimate_cost(self, request: VerificationRequest) -> CostEstimate:
        return CostEstimate(amount=0, estimated_units=0, unit_name="seconds")

    def transcribe(self, request: VerificationRequest) -> TranscriptResult:
        return TranscriptResult(
            request_id=request.request_id,
            transcript=request.expected_text,
            confidence=1.0,
            provider_id="mock",
            model_id="echo-v1",
            usage=ProviderUsage(),
        )
