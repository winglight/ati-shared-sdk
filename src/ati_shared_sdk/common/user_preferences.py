"""Persisted local user preferences."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "SUPPORTED_LANGUAGES",
    "UserPreferences",
    "UserPreferencesRepository",
    "get_user_preferences_repository",
    "normalize_language",
]

SUPPORTED_LANGUAGES = {"en", "zh"}


def normalize_language(value: object) -> str | None:
    """Return a supported UI language code, or None when unset/invalid."""

    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in SUPPORTED_LANGUAGES:
            return normalized
    return None


@dataclass(frozen=True, slots=True)
class UserPreferences:
    """Per-user local application preferences."""

    language: str | None = None

    def to_payload(self) -> dict[str, str | None]:
        return {"language": self.language}


class UserPreferencesRepository:
    """Small JSON-backed preference store for local authenticated users."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.RLock()

    def get(self, username: str) -> UserPreferences:
        key = self._normalize_username(username)
        with self._lock:
            payload = self._read()
        raw_preferences = payload.get(key)
        if not isinstance(raw_preferences, Mapping):
            return UserPreferences()
        return UserPreferences(language=normalize_language(raw_preferences.get("language")))

    def update(self, username: str, *, language: str | None = None) -> UserPreferences:
        key = self._normalize_username(username)
        normalized_language = normalize_language(language)
        if language is not None and normalized_language is None:
            raise ValueError("Unsupported language")
        with self._lock:
            payload = self._read()
            raw_preferences = payload.get(key)
            preferences = dict(raw_preferences) if isinstance(raw_preferences, Mapping) else {}
            if language is not None:
                preferences["language"] = normalized_language
            payload[key] = preferences
            self._write(payload)
        return UserPreferences(language=normalize_language(preferences.get("language")))

    def _read(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        with self._path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"Invalid user preferences payload at {self._path}")
        return payload

    def _write(self, payload: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        with temporary_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        temporary_path.replace(self._path)

    @staticmethod
    def _normalize_username(username: str) -> str:
        key = str(username or "").strip()
        if not key:
            raise ValueError("Username is required")
        return key


_REPOSITORY: UserPreferencesRepository | None = None


def _resolve_preferences_path() -> Path:
    configured_path = os.environ.get("USER_PREFERENCES_PATH")
    if configured_path:
        return Path(configured_path).expanduser()
    log_dir = Path(os.environ.get("LOG_DIR", "logs")).expanduser()
    return log_dir / "user_preferences.json"


def get_user_preferences_repository() -> UserPreferencesRepository:
    global _REPOSITORY
    if _REPOSITORY is None:
        _REPOSITORY = UserPreferencesRepository(_resolve_preferences_path())
    return _REPOSITORY
