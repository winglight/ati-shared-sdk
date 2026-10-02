"""Versioned local execution settings stored in the existing config repository."""
from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError

from ati_shared_sdk.common.execution_settings import AccountOrderSettings, GlobalExecutionSettings


class ExecutionSettingsConflict(ValueError):
    pass


class ExecutionSettingsStore:
    def __init__(self, repository: Any):
        self.repository = repository

    @staticmethod
    def key(account_id: str | None, profile_id: str | None = None) -> str:
        if account_id is None and profile_id is not None:
            return f"execution.profile.{profile_id}"
        return "execution.global" if account_id is None else f"execution.account.{account_id}"

    async def read(self, account_id: str | None = None, *, profile_id: str | None = None) -> dict[str, Any]:
        row = await self.repository.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?", (self.key(account_id, profile_id),)
        )
        model = GlobalExecutionSettings if account_id is None and profile_id is None else AccountOrderSettings
        if row is None:
            return {"revision": 0, "settings": model().model_dump(by_alias=True, exclude_none=True)}
        envelope = json.loads(row["config_value"])
        # Corrupt stored settings must not silently reset to defaults.
        settings = model.model_validate(envelope["settings"])
        return {"revision": int(envelope["revision"]), "settings": settings.model_dump(by_alias=True, exclude_none=True)}

    async def write(self, settings: BaseModel, *, expected_revision: int, account_id: str | None = None, profile_id: str | None = None) -> dict[str, Any]:
        if expected_revision < 0:
            raise ValueError("revision must be nonnegative")
        model = GlobalExecutionSettings if account_id is None and profile_id is None else AccountOrderSettings
        settings = model.model_validate(settings.model_dump(by_alias=True, exclude_none=True))
        key = self.key(account_id, profile_id)
        row = await self.repository.fetch_one("SELECT config_value FROM config WHERE config_key = ?", (key,))
        previous = row["config_value"] if row else None
        current_revision = int(json.loads(previous)["revision"]) if previous is not None else 0
        if current_revision != expected_revision:
            raise ExecutionSettingsConflict("Execution settings changed; reload before saving")
        envelope = {"revision": current_revision + 1, "settings": settings.model_dump(by_alias=True, exclude_none=True)}
        serialized = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
        if previous is None:
            try:
                await self.repository.execute(
                    "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                    (key, serialized, "Local execution settings"),
                )
            except IntegrityError as exc:
                raise ExecutionSettingsConflict("Execution settings changed; reload before saving") from exc
        else:
            result = await self.repository.execute(
                "UPDATE config SET config_value = ? WHERE config_key = ? AND config_value = ?",
                (serialized, key, previous),
            )
            if result.rowcount != 1:
                raise ExecutionSettingsConflict("Execution settings changed; reload before saving")
        return envelope
