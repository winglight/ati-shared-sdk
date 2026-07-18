"""Notification delivery preferences and dispatch helpers."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, MutableMapping, Sequence

import httpx

from ati_shared_sdk.database import BaseRepository

__all__ = [
    "ChannelPreferences",
    "NotificationSettings",
    "NotificationSettingsRepository",
    "NotificationSettingsManager",
    "NotificationDispatcher",
]


_CONFIG_KEY = "notifications.settings"
_DEFAULT_DESCRIPTION = "Notification delivery preferences"


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _clean_time(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    candidate = value.strip()
    if len(candidate) == 5 and candidate[2] == ":":
        hours, minutes = candidate.split(":", 1)
        if hours.isdigit() and minutes.isdigit():
            hour = int(hours)
            minute = int(minutes)
            if 0 <= hour < 24 and 0 <= minute < 60:
                return f"{hour:02d}:{minute:02d}"
    return fallback


@dataclass(slots=True)
class ChannelPreferences:
    """Per-event delivery preferences for each channel."""

    chrome: bool = True
    telegram: bool = False
    email: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "chrome": bool(self.chrome),
            "telegram": bool(self.telegram),
            "email": bool(self.email),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "ChannelPreferences":
        if data is None:
            return cls()
        return cls(
            chrome=_bool(data.get("chrome"), True),
            telegram=_bool(data.get("telegram"), False),
            email=_bool(data.get("email"), False),
        )


@dataclass(slots=True)
class TradingReminderSettings:
    """Notification channel preferences for trading reminders."""

    start_time: str = "20:30"
    end_time: str = "22:30"
    browser_enabled: bool = True
    telegram_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "startTime": self.start_time,
            "endTime": self.end_time,
            "browser": self.browser_enabled,
            "telegram": self.telegram_enabled,
        }

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, Any] | None, *, default_start: str = "20:30", default_end: str = "22:30"
    ) -> "TradingReminderSettings":
        if data is None:
            return cls()
        return cls(
            start_time=_clean_time(str(data.get("startTime")), default_start),
            end_time=_clean_time(str(data.get("endTime")), default_end),
            browser_enabled=_bool(data.get("browser"), True),
            telegram_enabled=_bool(data.get("telegram"), False),
        )


@dataclass(slots=True)
class NotificationSettings:
    """Runtime representation of persisted notification preferences."""

    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    email_enabled: bool = False
    email_address: str = ""
    modules: dict[str, ChannelPreferences] = field(default_factory=dict)
    reminder: TradingReminderSettings = field(default_factory=TradingReminderSettings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram": {
                "enabled": bool(self.telegram_enabled),
                "botToken": self.telegram_bot_token,
                "chatId": self.telegram_chat_id,
            },
            "email": {
                "enabled": bool(self.email_enabled),
                "address": self.email_address,
            },
            "modules": {key: prefs.to_dict() for key, prefs in self.modules.items()},
            "reminder": self.reminder.to_dict(),
        }

    def get_preferences(self, event_key: str) -> ChannelPreferences:
        return self.modules.get(event_key) or self.modules.get("default") or ChannelPreferences()

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        module_definitions: Mapping[str, str],
        defaults: "NotificationSettings | None" = None,
    ) -> "NotificationSettings":
        base = defaults or NotificationSettings()
        if data is None:
            return copy.deepcopy(base)

        telegram = data.get("telegram") if isinstance(data, MutableMapping) else {}
        email = data.get("email") if isinstance(data, MutableMapping) else {}
        modules_data = data.get("modules") if isinstance(data, MutableMapping) else {}

        modules: dict[str, ChannelPreferences] = {}
        for key in module_definitions:
            source = modules_data.get(key) if isinstance(modules_data, Mapping) else None
            modules[key] = ChannelPreferences.from_mapping(source)

        reminder = TradingReminderSettings.from_mapping(data.get("reminder") if isinstance(data, Mapping) else None)

        return cls(
            telegram_enabled=_bool((telegram or {}).get("enabled"), base.telegram_enabled),
            telegram_bot_token=str((telegram or {}).get("botToken") or base.telegram_bot_token),
            telegram_chat_id=str((telegram or {}).get("chatId") or base.telegram_chat_id),
            email_enabled=_bool((email or {}).get("enabled"), base.email_enabled),
            email_address=str((email or {}).get("address") or base.email_address),
            modules=modules,
            reminder=reminder,
        )


class NotificationSettingsRepository(BaseRepository):
    """MariaDB-backed persistence for notification preference settings."""

    CONFIG_KEY = _CONFIG_KEY
    DEFAULT_DESCRIPTION = _DEFAULT_DESCRIPTION

    async def load(self) -> tuple[dict[str, Any], str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, description FROM config WHERE config_key = ?",
            (self.CONFIG_KEY,),
        )
        if row is None:
            return None
        if isinstance(row, Mapping):
            raw_value = row.get("config_value")
            description = row.get("description")
        else:
            raw_value = row[0] if len(row) > 0 else None
            description = row[1] if len(row) > 1 else None

        if isinstance(raw_value, (bytes, bytearray)):
            raw_value = raw_value.decode("utf-8")

        if raw_value in (None, ""):
            return ({}, description)

        try:
            data = json.loads(str(raw_value))
        except json.JSONDecodeError as exc:  # pragma: no cover - defensive parsing guard
            raise ValueError("Stored notification settings payload is invalid JSON") from exc

        if isinstance(data, Mapping):
            payload = dict(data)
        else:
            payload = {}

        return payload, description

    async def save(self, payload: Mapping[str, Any], description: str | None = None) -> None:
        serialized = json.dumps(dict(payload), ensure_ascii=False)
        description = description if description is not None else self.DEFAULT_DESCRIPTION
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, description, self.CONFIG_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (self.CONFIG_KEY, serialized, description),
            )


class NotificationSettingsManager:
    """Load and persist notification preference data.

    Settings are stored in the database ``config`` table via
    :class:`NotificationSettingsRepository`. Legacy JSON files are migrated on
    first access so subsequent reads no longer depend on the filesystem.
    """

    DEFAULT_MODULES: Mapping[str, str] = {
        "default": "General Notifications",
        "order_filled": "Order Filled",
        "position_opened": "Position Opened",
        "position_closed": "Position Closed",
        "risk_rule": "Risk Rule",  # Includes activations/deactivations
        "risk_circuit_breaker": "Risk Circuit Breaker",
        "take_profit": "Take Profit Triggered",
        "stop_loss": "Stop Loss Triggered",
        "strategy_started": "Strategy Started",
        "strategy_stopped": "Strategy Stopped",
        "queue_status": "Queue Status",
    }

    _TELEGRAM_ENABLED_DEFAULTS: Sequence[str] = ("default", "order_filled")

    def __init__(
        self,
        *,
        module_definitions: Mapping[str, str] | None = None,
        logger: logging.Logger | None = None,
        repository: NotificationSettingsRepository | None = None,
        settings_path: str | Path | None = None,
    ) -> None:
        self._logger = logger or logging.getLogger(__name__)
        self._definitions = dict(self.DEFAULT_MODULES)
        if module_definitions:
            self._definitions.update({str(key): str(value) for key, value in module_definitions.items()})
        self._lock = asyncio.Lock()
        self._repository = repository
        self._loaded = False
        self._description = _DEFAULT_DESCRIPTION
        self._path = self._resolve_settings_path(settings_path)
        self._file_consumed = False
        self._default_settings = NotificationSettings(
            modules=self._build_default_modules(),
            reminder=TradingReminderSettings(),
        )
        self._settings = copy.deepcopy(self._default_settings)

    @property
    def definitions(self) -> Mapping[str, str]:
        return dict(self._definitions)

    async def configure_repository(
        self, repository: NotificationSettingsRepository | None
    ) -> None:
        async with self._lock:
            previous_settings = copy.deepcopy(self._settings) if self._loaded else None
            self._repository = repository
            if repository is None:
                self._description = _DEFAULT_DESCRIPTION
                if previous_settings is not None:
                    self._settings = previous_settings
                else:
                    self._settings = copy.deepcopy(self._default_settings)
                self._loaded = True
                return
            self._loaded = False
            await self._ensure_loaded_unlocked(prefer=previous_settings)

    async def get_settings(self) -> NotificationSettings:
        async with self._lock:
            await self._ensure_loaded_unlocked()
            return copy.deepcopy(self._settings)

    async def update_settings(self, settings: NotificationSettings) -> NotificationSettings:
        async with self._lock:
            await self._ensure_loaded_unlocked()
            self._settings = copy.deepcopy(settings)
            for key in self._definitions:
                if key not in self._settings.modules:
                    self._settings.modules[key] = self._default_channel_preferences(key)
            await self._persist_unlocked()
            return copy.deepcopy(self._settings)

    async def _ensure_loaded_unlocked(
        self, *, prefer: NotificationSettings | None = None
    ) -> None:
        if self._loaded:
            return

        loaded_mapping: Mapping[str, Any] | None = None
        description = self._description
        update_description = False
        should_persist = False

        if self._repository is not None:
            try:
                record = await self._repository.load()
            except Exception as exc:  # pragma: no cover - defensive logging
                self._logger.warning("Failed to load notification settings from repository: %s", exc)
            else:
                if record is not None:
                    loaded_mapping, description = record
                    update_description = not description

        if loaded_mapping is None:
            file_payload = self._load_from_file()
            if file_payload is not None:
                loaded_mapping = file_payload
                should_persist = self._repository is not None

        if loaded_mapping is not None:
            self._apply_module_definitions(loaded_mapping)
            self._settings = NotificationSettings.from_mapping(
                loaded_mapping,
                module_definitions=self._definitions,
                defaults=self._default_settings,
            )
            if self._repository is not None and not loaded_mapping:
                should_persist = True
        elif prefer is not None:
            self._settings = copy.deepcopy(prefer)
            should_persist = self._repository is not None
        else:
            self._settings = copy.deepcopy(self._default_settings)
            should_persist = self._repository is not None

        for key in self._definitions:
            if key not in self._settings.modules:
                self._settings.modules[key] = self._default_channel_preferences(key)

        self._description = description or _DEFAULT_DESCRIPTION
        self._loaded = True

        if self._repository is not None and (should_persist or update_description):
            await self._persist_unlocked()

    async def _persist_unlocked(self) -> None:
        payload = self._settings.to_dict()
        payload["moduleDefinitions"] = dict(self._definitions)
        self._persist_to_file(payload)
        if self._repository is None:
            self._logger.debug(
                "Notification settings repository not configured; persisted to file only"
            )
            return
        await self._repository.save(payload, self._description or _DEFAULT_DESCRIPTION)

    def _persist_to_file(self, payload: Mapping[str, Any]) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(dict(payload), ensure_ascii=False, indent=2)
            tmp_path = self._path.with_name(f"{self._path.name}.tmp")
            tmp_path.write_text(serialized + "\n", encoding="utf-8")
            tmp_path.replace(self._path)
        except Exception as exc:  # pragma: no cover - defensive persistence guard
            self._logger.warning(
                "Failed to persist notification settings to %s: %s", self._path, exc
            )

    def _load_from_file(self) -> Mapping[str, Any] | None:
        if self._path is None:
            return None
        if self._file_consumed:
            return None
        self._file_consumed = True
        try:
            if not self._path.exists():
                return None
            raw = self._path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except FileNotFoundError:
            return None
        except Exception as exc:  # pragma: no cover - corrupt file should not crash
            self._logger.warning("Failed to load notification settings from %s: %s", self._path, exc)
            return None
        if not isinstance(parsed, Mapping):
            self._logger.warning(
                "Notification settings file %s does not contain an object", self._path
            )
            return None
        return dict(parsed)

    def _build_default_modules(self) -> dict[str, ChannelPreferences]:
        modules: dict[str, ChannelPreferences] = {}
        for key in self._definitions:
            modules[key] = self._default_channel_preferences(key)
        return modules

    def _default_channel_preferences(self, key: str) -> ChannelPreferences:
        if key in self._TELEGRAM_ENABLED_DEFAULTS:
            return ChannelPreferences(telegram=True)
        return ChannelPreferences()

    def _apply_module_definitions(self, payload: Mapping[str, Any]) -> None:
        definitions = payload.get("moduleDefinitions") if isinstance(payload, Mapping) else None
        if not isinstance(definitions, Mapping):
            return
        normalized = {str(key): str(value) for key, value in definitions.items()}
        if not normalized:
            return
        self._definitions.update(normalized)
        self._default_settings = NotificationSettings(
            modules=self._build_default_modules(),
            reminder=TradingReminderSettings(),
        )

    def _resolve_settings_path(self, path: str | Path | None) -> Path | None:
        if path is None:
            base_dir = Path(__file__).resolve().parents[2]
            return base_dir / "data" / "notification_settings.json"
        resolved = Path(path)
        return resolved


class NotificationDispatcher:
    """Dispatch notifications to external channels based on preferences."""

    def __init__(
        self,
        settings_manager: NotificationSettingsManager,
        *,
        logger: logging.Logger | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings_manager = settings_manager
        self._logger = logger or logging.getLogger(__name__)
        self._client = http_client or httpx.AsyncClient(timeout=10.0)
        self._owns_client = http_client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def dispatch(self, notification: "Notification") -> None:
        settings = await self._settings_manager.get_settings()
        event_key = str(notification.metadata.get("event") or notification.category or "default")
        preferences = settings.get_preferences(event_key)

        tasks = []
        if preferences.telegram and settings.telegram_enabled:
            tasks.append(self._send_telegram(notification, settings))
        if preferences.email and settings.email_enabled:
            tasks.append(self._send_email(notification, settings))

        if not tasks:
            return

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                self._logger.warning("Notification dispatch failed: %s", result)

    async def _send_telegram(self, notification: "Notification", settings: NotificationSettings) -> None:
        if not settings.telegram_bot_token or not settings.telegram_chat_id:
            self._logger.debug("Telegram notifications disabled due to missing credentials")
            return
        message = self._format_message(notification)
        url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
        payload = {"chat_id": settings.telegram_chat_id, "text": message}
        response = await self._client.post(url, json=payload)
        response.raise_for_status()

    async def _send_email(self, notification: "Notification", settings: NotificationSettings) -> None:
        if not settings.email_address:
            self._logger.debug("Email notifications disabled due to missing address")
            return
        # In this reference implementation we log the email payload instead of
        # performing an SMTP transaction. Integrations can override this class
        # or provide a subclass to deliver messages via their preferred provider.
        subject = notification.title or notification.category or "System Notification"
        message = self._format_message(notification)
        self._logger.info(
            "Email notification queued: to=%s subject=%s body=%s",
            settings.email_address,
            subject,
            message,
        )

    @staticmethod
    def _format_message(notification: "Notification") -> str:
        title = notification.title or notification.category or "Notification"
        return f"{title}\n{notification.message}"


try:  # pragma: no cover - avoid circular import at runtime
    from .notifications import Notification
except Exception:  # pragma: no cover - type checking only
    Notification = Any  # type: ignore
