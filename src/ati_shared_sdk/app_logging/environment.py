"""Helpers for constructing logging configuration from environment variables."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Literal, Mapping, MutableMapping, cast

from .config import LoggingConfig

__all__ = ["build_logging_config"]


_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}
_MODULE_PATTERN = re.compile(r"[^a-z0-9]+")


def _slugify(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    slug = _MODULE_PATTERN.sub("_", value.lower()).strip("_")
    return slug or fallback


def _coerce_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    value = raw.strip().lower()
    if not value:
        return default
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    return default


def _coerce_int(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _coerce_protocol(raw: str | None, default: str = "tcp") -> str:
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"tcp", "udp"}:
        return value
    return default


def build_logging_config(
    *,
    module_name: str | None = None,
    app_name: str | None = None,
    env: Mapping[str, str] | None = None,
    default_directory: str | os.PathLike[str] = "logs",
    fallback_module_name: str = "service",
    stream_default: bool = True,
) -> LoggingConfig:
    """Construct a :class:`LoggingConfig` using environment overrides."""

    env_mapping: Mapping[str, str]
    env_mapping = env or os.environ

    module_candidate = env_mapping.get("LOG_MODULE_NAME")
    module_slug = _slugify(module_candidate, fallback_module_name)
    if module_candidate is None:
        if module_name is not None:
            module_slug = _slugify(module_name, fallback_module_name)
        else:
            module_slug = _slugify(app_name, fallback_module_name)

    base_directory = env_mapping.get("LOG_DIRECTORY") or env_mapping.get("LOG_DIR")
    if base_directory is None:
        base_directory = str(default_directory)

    log_dir = Path(base_directory) / module_slug

    level = env_mapping.get("LOG_LEVEL", "INFO")
    rotation = env_mapping.get("LOG_ROTATION", "midnight")
    retention_days = _coerce_int(env_mapping.get("LOG_RETENTION_DAYS"), 7)
    json_format = _coerce_bool(env_mapping.get("LOG_JSON"), True)
    stream = _coerce_bool(env_mapping.get("LOG_STREAM"), stream_default)
    elk_enabled = _coerce_bool(env_mapping.get("ELK_ENABLED"), False)
    elk_host = env_mapping.get("ELK_HOST")
    elk_port_raw = env_mapping.get("ELK_PORT")
    elk_port = _coerce_int(elk_port_raw, -1)
    if elk_port <= 0:
        elk_port = None
    elk_protocol = cast(Literal["tcp", "udp"], _coerce_protocol(env_mapping.get("ELK_PROTOCOL"), "tcp"))
    elk_extra_fields: MutableMapping[str, object] = {}
    elk_static_fields = env_mapping.get("ELK_STATIC_FIELDS")
    if elk_static_fields:
        try:
            parsed = json.loads(elk_static_fields)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, Mapping):
            elk_extra_fields = {str(key): value for key, value in parsed.items()}

    formatter_kwargs: MutableMapping[str, object] = {}
    if not json_format:
        log_format = env_mapping.get("LOG_FORMAT")
        if log_format:
            formatter_kwargs["fmt"] = log_format
        date_format = env_mapping.get("LOG_DATEFMT") or env_mapping.get("LOG_DATE_FORMAT")
        if date_format:
            formatter_kwargs["datefmt"] = date_format

    return LoggingConfig(
        module_name=module_slug,
        log_dir=log_dir,
        level=level,
        rotation=rotation,
        retention_days=retention_days,
        json_format=json_format,
        stream=stream,
        formatter_kwargs=dict(formatter_kwargs),
        elk_enabled=elk_enabled,
        elk_host=elk_host,
        elk_port=elk_port,
        elk_protocol=elk_protocol,
        elk_extra_fields=dict(elk_extra_fields),
    )

