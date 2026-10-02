"""Configuration helpers for the risk engine."""

from __future__ import annotations

import os
from dataclasses import dataclass

from .models import RiskEventLevel

__all__ = ["RiskEngineSettings", "load_risk_settings"]


@dataclass(slots=True, frozen=True)
class RiskEngineSettings:
    """Runtime configuration knobs influencing risk evaluations."""

    trailing_cooldown_seconds: float = 5.0
    exit_cooldown_seconds: float = 3.0
    default_reduce_fraction: float = 1.0
    violation_event_level: RiskEventLevel = RiskEventLevel.CRITICAL
    warning_event_level: RiskEventLevel = RiskEventLevel.WARNING
    info_event_level: RiskEventLevel = RiskEventLevel.INFO
    position_epsilon: float = 1e-4
    match_by_root_symbol: bool = True
    support_wildcard: bool = True


def _coerce_float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _coerce_level(value: str | None, default: RiskEventLevel) -> RiskEventLevel:
    if value is None or value.strip() == "":
        return default
    try:
        return RiskEventLevel(value.strip().lower())
    except ValueError:
        return default


def _coerce_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    trimmed = value.strip().lower()
    if trimmed in ("1", "true", "yes", "on"):
        return True
    if trimmed in ("0", "false", "no", "off"):
        return False
    return default


def load_risk_settings(env: dict[str, str] | None = None) -> RiskEngineSettings:
    """Load :class:`RiskEngineSettings` from environment variables."""

    env = env or os.environ
    defaults = RiskEngineSettings()
    return RiskEngineSettings(
        trailing_cooldown_seconds=_coerce_float(
            env.get("RISK_TRAILING_COOLDOWN"), defaults.trailing_cooldown_seconds
        ),
        exit_cooldown_seconds=_coerce_float(
            env.get("RISK_EXIT_COOLDOWN"), defaults.exit_cooldown_seconds
        ),
        default_reduce_fraction=_coerce_float(
            env.get("RISK_DEFAULT_REDUCE_FRACTION"), defaults.default_reduce_fraction
        ),
        violation_event_level=_coerce_level(
            env.get("RISK_VIOLATION_EVENT_LEVEL"), defaults.violation_event_level
        ),
        warning_event_level=_coerce_level(
            env.get("RISK_WARNING_EVENT_LEVEL"), defaults.warning_event_level
        ),
        info_event_level=_coerce_level(
            env.get("RISK_INFO_EVENT_LEVEL"), defaults.info_event_level
        ),
        position_epsilon=_coerce_float(
            env.get("RISK_POSITION_EPSILON"), defaults.position_epsilon
        ),
        match_by_root_symbol=_coerce_bool(
            env.get("RISK_MATCH_BY_ROOT_SYMBOL"), defaults.match_by_root_symbol
        ),
        support_wildcard=_coerce_bool(
            env.get("RISK_SUPPORT_WILDCARD"), defaults.support_wildcard
        ),
    )
