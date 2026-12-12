from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from audiobook.providers.registry import ProviderConfig


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class AppConfig:
    workspace: Path
    providers: ProviderConfig
    voice: str = "Samantha"

    @classmethod
    def from_env(cls, workspace: Path | None = None) -> AppConfig:
        root = workspace or Path(os.getenv("AUDIOBOOK_WORKSPACE", "workspace"))
        return cls(
            workspace=root.resolve(),
            providers=ProviderConfig(
                editorial=os.getenv("AUDIOBOOK_EDITORIAL_PROVIDER", "mock"),
                speech=os.getenv("AUDIOBOOK_SPEECH_PROVIDER", "macos"),
                verifier=os.getenv("AUDIOBOOK_VERIFIER_PROVIDER", "mock"),
                allow_paid_providers=_bool_env("AUDIOBOOK_ALLOW_PAID_PROVIDERS", False),
                max_external_cost_usd=float(os.getenv("AUDIOBOOK_MAX_EXTERNAL_COST_USD", "0")),
            ),
            voice=os.getenv("AUDIOBOOK_VOICE", "Samantha"),
        )
