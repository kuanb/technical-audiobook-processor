from __future__ import annotations

import json
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

KeyName = Literal["google", "openai"]
_BUNDLE_ACCOUNT = "providers-v1"
_KEYS = TypeAdapter(dict[KeyName, str | None])
_PRESENCE = TypeAdapter(dict[KeyName, bool])


class KeychainInteractionRequired(ValueError):
    pass


class DesktopPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_budget_usd: float = Field(default=10.0, ge=0, allow_inf_nan=False)


class DesktopSettings:
    def __init__(self, workspace: Path, keychain: Path) -> None:
        self.path = workspace / "desktop-settings.json"
        self.keychain = keychain
        self._keys: dict[KeyName, str | None] | None = None
        self._legacy_keys: dict[KeyName, str] = {}
        self._key_lock = Lock()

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

    def _credential(self, action: str, account: str, value: str = "") -> str | None:
        try:
            result = subprocess.run(
                [str(self.keychain), "--credential", action, account],
                input=value,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError(
                "The Mac Keychain is unavailable. Unlock it and reopen the app."
            ) from None
        if result.returncode == 4 or (result.returncode == 6 and action in {"exists", "status"}):
            return None
        if result.returncode == 6 and action == "peek":
            raise KeychainInteractionRequired("Keychain needs authorization to read this key.")
        if result.returncode == 5:
            raise ValueError("Keychain access was canceled. Try again to allow cloud access.")
        if result.returncode != 0:
            raise ValueError("The Mac Keychain could not complete the request.")
        return result.stdout

    def _cached_keys(self, action: Literal["peek", "read"] = "read") -> dict[KeyName, str | None]:
        if self._keys is None:
            try:
                value = self._credential(action, _BUNDLE_ACCOUNT)
                self._keys = _KEYS.validate_json(value) if value is not None else {}
            except ValidationError:
                raise ValueError("The saved Keychain entry could not be read.") from None
        return self._keys

    def _bundle_status(self) -> dict[KeyName, bool] | None:
        try:
            metadata = self._credential("status", _BUNDLE_ACCOUNT)
            return _PRESENCE.validate_json(metadata) if metadata is not None else None
        except ValidationError:
            raise ValueError("The saved Keychain entry could not be read.") from None

    def configured_keys(self, *names: KeyName) -> dict[KeyName, bool]:
        with self._key_lock:
            if self._keys is not None:
                presence = {name: bool(key) for name, key in self._keys.items()}
            else:
                presence = self._bundle_status() or {}
            return {
                name: presence[name]
                if name in presence
                else (name in self._legacy_keys or self._credential("exists", name) is not None)
                for name in names
            }

    def has_key(self, name: KeyName) -> bool:
        return self.configured_keys(name)[name]

    def _legacy_key(self, name: KeyName, action: Literal["peek", "read"] = "read") -> str | None:
        if name not in self._legacy_keys:
            value = self._credential(action, name)
            if value is not None:
                self._legacy_keys[name] = value
        return self._legacy_keys.get(name)

    def get_key(self, name: KeyName) -> str | None:
        with self._key_lock:
            if self._keys is None and name in self._legacy_keys:
                return self._legacy_keys[name]
            try:
                keys = self._cached_keys("peek")
            except KeychainInteractionRequired:
                presence = self._bundle_status()
                if presence is not None and name not in presence:
                    return self._legacy_key(name)
                keys = self._cached_keys()
                if name in keys:
                    return keys[name]
                # Reading the shared entry already used this request's authorization.
                try:
                    return self._legacy_key(name, "peek")
                except KeychainInteractionRequired:
                    raise ValueError(
                        "This provider key is saved separately. Try again to allow access to it."
                    ) from None
            if name in keys:
                return keys[name]
            return self._legacy_key(name)

    def update_keys(self, changes: dict[KeyName, str | None]) -> None:
        normalized: dict[KeyName, str | None] = {}
        for name, value in changes.items():
            key = value.strip() if value is not None else None
            if key is not None and (
                not key or len(key) > 1_024 or any(not 33 <= ord(c) <= 126 for c in key)
            ):
                raise ValueError("Enter a single API key with no spaces.")
            normalized[name] = key
        if not normalized:
            return
        with self._key_lock:
            keys = {**self._cached_keys(), **normalized}
            for name, value in normalized.items():
                if value is None:
                    self._credential("delete", name)
                    self._legacy_keys.pop(name, None)
            self._credential("write", _BUNDLE_ACCOUNT, json.dumps(keys))
            self._keys = keys
            for name in normalized:
                self._legacy_keys.pop(name, None)
