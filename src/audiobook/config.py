from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from audiobook.providers.google_tts import DEFAULT_VOICE
from audiobook.providers.registry import ProviderConfig


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class AppConfig:
    workspace: Path
    providers: ProviderConfig
    voice: str = "Samantha"
    locale: str = "en-US"
    speaking_rate: float = 1.0
    workspace_budget_usd: float | None = None
    pdf_ocr_helper: Path | None = None

    @classmethod
    def from_env(cls, workspace: Path | None = None) -> AppConfig:
        root = workspace or Path(os.getenv("AUDIOBOOK_WORKSPACE", "workspace"))
        speech = os.getenv("AUDIOBOOK_SPEECH_PROVIDER", "macos")
        budget = os.getenv("AUDIOBOOK_WORKSPACE_BUDGET_USD")
        ocr_helper = os.getenv("AUDIOBOOK_PDF_OCR_HELPER")
        return cls(
            workspace=root.resolve(),
            providers=ProviderConfig(
                editorial=os.getenv("AUDIOBOOK_EDITORIAL_PROVIDER", "source"),
                speech=speech,
                verifier=os.getenv("AUDIOBOOK_VERIFIER_PROVIDER", "mock"),
                allow_paid_providers=_bool_env("AUDIOBOOK_ALLOW_PAID_PROVIDERS", False),
                max_external_cost_usd=float(os.getenv("AUDIOBOOK_MAX_EXTERNAL_COST_USD", "0")),
            ),
            voice=os.getenv("AUDIOBOOK_VOICE", DEFAULT_VOICE if speech == "google" else "Samantha"),
            locale=os.getenv("AUDIOBOOK_SPEECH_LOCALE", "en-US"),
            speaking_rate=float(os.getenv("AUDIOBOOK_SPEAKING_RATE", "1")),
            workspace_budget_usd=float(budget) if budget is not None else None,
            pdf_ocr_helper=Path(ocr_helper) if ocr_helper else None,
        )
