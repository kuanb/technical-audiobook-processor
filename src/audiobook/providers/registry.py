from __future__ import annotations

import math
from dataclasses import dataclass, field

from audiobook.providers.contracts import EditorialProvider, SpeechProvider, SpeechVerifier
from audiobook.providers.google_tts import GoogleCloudSpeechProvider
from audiobook.providers.macos_tts import MacOSSaySpeechProvider
from audiobook.providers.mock import MockEditorialProvider, MockSpeechProvider, MockSpeechVerifier
from audiobook.providers.source import SourceEditorialProvider


class ProviderConfigurationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    editorial: str = "source"
    speech: str = "macos"
    verifier: str = "mock"
    allow_paid_providers: bool = False
    max_external_cost_usd: float = 0.0
    google_api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not math.isfinite(self.max_external_cost_usd) or self.max_external_cost_usd < 0:
            raise ProviderConfigurationError("External cost limit must be finite and nonnegative")


@dataclass(frozen=True, slots=True)
class ProviderRegistry:
    editorial: EditorialProvider
    speech: SpeechProvider
    verifier: SpeechVerifier
    config: ProviderConfig

    @classmethod
    def from_config(cls, config: ProviderConfig) -> ProviderRegistry:
        editorial_factories = {"mock": MockEditorialProvider, "source": SourceEditorialProvider}
        speech_factories = {
            "mock": MockSpeechProvider,
            "macos": MacOSSaySpeechProvider,
            "google": lambda: GoogleCloudSpeechProvider(config.google_api_key),
        }
        verifier_factories = {"mock": MockSpeechVerifier}
        try:
            editorial = editorial_factories[config.editorial]()
            speech = speech_factories[config.speech]()
            verifier = verifier_factories[config.verifier]()
        except KeyError as exc:
            raise ProviderConfigurationError(
                f"Provider {exc.args[0]!r} is unavailable. No fallback was attempted."
            ) from exc
        if not config.allow_paid_providers:
            providers = (editorial.capabilities, verifier.capabilities)
            if any(not provider.local for provider in providers):
                raise ProviderConfigurationError("Paid/external providers require explicit opt-in")
        return cls(editorial=editorial, speech=speech, verifier=verifier, config=config)
