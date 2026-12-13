from __future__ import annotations

import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

KeyName = Literal["google", "openai"]


class DesktopPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_budget_usd: float = Field(default=10.0, ge=0, allow_inf_nan=False)


class DesktopSettings:
    def __init__(self, workspace: Path, keychain: Path) -> None:
        self.path = workspace / "desktop-settings.json"
        self.keychain = keychain

    def preferences(self) -> DesktopPreferences:
        if self.path.is_file():
            return DesktopPreferences.model_validate_json(self.path.read_bytes())
        return DesktopPreferences()

    def save_preferences(self, preferences: DesktopPreferences) -> None:
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(preferences.model_dump_json(indent=2).encode())
                file.close()
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)

    def _credential(self, action: str, name: KeyName, value: str = "") -> str | None:
        try:
            result = subprocess.run(
                [str(self.keychain), "--credential", action, name],
                input=value,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError(
                "The Mac Keychain is unavailable. Unlock it and reopen the app."
            ) from None
        if result.returncode == 4:
            return None
        if result.returncode != 0:
            raise ValueError("The Mac Keychain could not complete the request.")
        return result.stdout

    def has_key(self, name: KeyName) -> bool:
        return self._credential("exists", name) is not None

    def get_key(self, name: KeyName) -> str | None:
        return self._credential("read", name)

    def save_key(self, name: KeyName, value: str) -> None:
        key = value.strip()
        if not key or len(key) > 1_024 or any(c.isspace() or not c.isascii() for c in key):
            raise ValueError("Enter a single API key with no spaces.")
        self._credential("write", name, key)

    def clear_key(self, name: KeyName) -> None:
        self._credential("delete", name)
