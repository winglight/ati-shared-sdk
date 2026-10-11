"""Workflow timeframe normalization helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

DEFAULT_WORKFLOW_TIMEFRAME = "5m"
MARKET_BARS_NODE_TYPES = {"source.market_bars", "input.market_bars"}

_TIMEFRAME_PATTERN = re.compile(r"^\s*(?:(?i:bar_))?(?P<value>\d+)\s*(?P<unit>[A-Za-z]+)\s*$")
_INVALID_TIMEFRAME_TOKENS = {
    "auto",
    "chart",
    "chart_timeframe",
    "current_timeframe",
    "default",
    "primary_timeframe",
    "timeframe",
    "{{timeframe}}",
}
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
    "mo": 2592000,
}
_UNIT_ALIASES = {
    "s": "s",
    "sec": "s",
    "secs": "s",
    "second": "s",
    "seconds": "s",
    "m": "m",
    "min": "m",
    "mins": "m",
    "minute": "m",
    "minutes": "m",
    "h": "h",
    "hr": "h",
    "hrs": "h",
    "hour": "h",
    "hours": "h",
    "d": "d",
    "day": "d",
    "days": "d",
    "w": "w",
    "week": "w",
    "weeks": "w",
    "mo": "mo",
    "mon": "mo",
    "month": "mo",
    "months": "mo",
}
_WORD_ALIASES = {
    "daily": "1d",
    "weekly": "1w",
    "monthly": "1mo",
    "hourly": "1h",
}


def normalize_workflow_timeframe_token(value: Any) -> str | None:
    """Return a canonical workflow timeframe token, or None for placeholders."""

    if value is None:
        return None
    token = str(value).strip()
    if not token:
        return None
    lowered = token.lower()
    if lowered in _INVALID_TIMEFRAME_TOKENS or lowered.startswith("{{"):
        return None
    if lowered in _WORD_ALIASES:
        return _WORD_ALIASES[lowered]

    match = _TIMEFRAME_PATTERN.match(token)
    if not match:
        return None
    value_int = int(match.group("value"))
    if value_int <= 0:
        return None
    raw_unit = match.group("unit")
    if raw_unit == "M":
        unit = "mo"
    else:
        unit = _UNIT_ALIASES.get(raw_unit.lower())
    if unit is None:
        return None
    return f"{value_int}{unit}"


def workflow_timeframe_seconds(value: Any) -> int | None:
    token = normalize_workflow_timeframe_token(value)
    if token is None:
        return None
    match = _TIMEFRAME_PATTERN.match(token)
    if not match:
        return None
    unit = match.group("unit")
    seconds = _UNIT_SECONDS.get(unit)
    if seconds is None:
        return None
    return int(match.group("value")) * seconds


def require_fixed_bar_timeframe_seconds(value: Any) -> int:
    """Resolve a fixed bar interval; calendar months require calendar-aware support.

    Duration/lookback values (for example ``300 bars``) are a separate contract.
    Unlike the legacy runtime parser, this never guesses a five-minute interval.
    """
    token = normalize_workflow_timeframe_token(value)
    if token is None:
        raise ValueError(f"Invalid bar timeframe: {value!r}; a concrete positive bar interval is required")
    if token.endswith("mo"):
        raise ValueError("Calendar-month bar timeframes require a calendar-aware runtime")
    seconds = workflow_timeframe_seconds(token)
    if seconds is None:
        raise ValueError(f"Unsupported fixed bar timeframe: {value!r}")
    return seconds


def select_smallest_workflow_timeframe(
    values: Iterable[Any],
    *,
    default: str = DEFAULT_WORKFLOW_TIMEFRAME,
) -> str:
    candidates: list[tuple[int, int, str]] = []
    for index, value in enumerate(values):
        normalized = normalize_workflow_timeframe_token(value)
        seconds = workflow_timeframe_seconds(normalized)
        if normalized is not None and seconds is not None:
            candidates.append((seconds, index, normalized))
    if not candidates:
        return default
    return min(candidates)[2]


def normalize_workflow_payload_timeframes(
    workflow: dict[str, Any],
    *,
    default: str = DEFAULT_WORKFLOW_TIMEFRAME,
) -> str:
    """Normalize workflow timeframes without replacing an explicit primary.

    ``universeSpec.primaryTimeframe`` and ``executionProfile.timeframe`` are
    strategy-level choices supplied by AI generation or a user edit. Market-bar
    nodes describe available inputs and must not silently replace that choice.
    The former smallest-input rule remains only as a compatibility fallback when
    neither strategy-level field contains a concrete timeframe.
    """

    explicit_node_timeframes = {
        normalized
        for value in _workflow_market_node_timeframe_candidates(workflow)
        if (normalized := normalize_workflow_timeframe_token(value)) is not None
    }
    execution_profile = _ensure_mapping(workflow, "executionProfile")
    universe_spec = _ensure_mapping(workflow, "universeSpec")
    execution_primary = normalize_workflow_timeframe_token(execution_profile.get("timeframe"))
    universe_primary = normalize_workflow_timeframe_token(universe_spec.get("primaryTimeframe"))
    explicit_primary = universe_primary or execution_primary
    if explicit_primary is None:
        values = (
            list(explicit_node_timeframes)
            if explicit_node_timeframes
            else list(_workflow_legacy_timeframe_candidates(workflow))
        )
        primary = select_smallest_workflow_timeframe(values, default=default)
        execution_profile["timeframe"] = primary
        universe_spec["primaryTimeframe"] = primary
    else:
        primary = explicit_primary
        if execution_primary is None:
            execution_profile["timeframe"] = primary
        if universe_primary is None:
            universe_spec["primaryTimeframe"] = primary

    for node in workflow.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type") not in MARKET_BARS_NODE_TYPES:
            continue
        config = node.get("config")
        if not isinstance(config, dict):
            config = {}
            node["config"] = config
        normalized = normalize_workflow_timeframe_token(config.get("timeframe") or config.get("interval"))
        config["timeframe"] = normalized or primary

    _normalize_subscription_timeframes(
        execution_profile.get("subscriptionTargets"),
        primary,
        allowed_timeframes=explicit_node_timeframes or None,
    )
    data_subscription_spec = _ensure_mapping(workflow, "dataSubscriptionSpec")
    subscriptions = data_subscription_spec.get("subscriptions")
    if not isinstance(subscriptions, list):
        subscriptions = []
        data_subscription_spec["subscriptions"] = subscriptions
    _normalize_subscription_timeframes(
        subscriptions,
        primary,
        allowed_timeframes=explicit_node_timeframes or None,
    )
    return primary


def _workflow_market_node_timeframe_candidates(workflow: Mapping[str, Any]) -> Iterable[Any]:
    nodes = workflow.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, Mapping) or node.get("type") not in MARKET_BARS_NODE_TYPES:
                continue
            config = node.get("config")
            if isinstance(config, Mapping):
                yield config.get("timeframe")
                yield config.get("interval")


def _workflow_legacy_timeframe_candidates(workflow: Mapping[str, Any]) -> Iterable[Any]:
    data_subscription_spec = workflow.get("dataSubscriptionSpec")
    if isinstance(data_subscription_spec, Mapping):
        subscriptions = data_subscription_spec.get("subscriptions")
        if isinstance(subscriptions, list):
            for subscription in subscriptions:
                if isinstance(subscription, Mapping) and str(subscription.get("stream") or "bars") == "bars":
                    yield subscription.get("timeframe")

    execution_profile = workflow.get("executionProfile")
    if isinstance(execution_profile, Mapping):
        subscription_targets = execution_profile.get("subscriptionTargets")
        if isinstance(subscription_targets, list):
            for target in subscription_targets:
                if isinstance(target, Mapping) and str(target.get("stream") or "bars") == "bars":
                    yield target.get("timeframe")
        yield execution_profile.get("timeframe")

    universe_spec = workflow.get("universeSpec")
    if isinstance(universe_spec, Mapping):
        yield universe_spec.get("primaryTimeframe")


def _normalize_subscription_timeframes(
    items: Any,
    primary: str,
    *,
    allowed_timeframes: set[str] | None = None,
) -> None:
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict) or str(item.get("stream") or "bars") != "bars":
            continue
        normalized = normalize_workflow_timeframe_token(item.get("timeframe"))
        item["timeframe"] = (
            normalized
            if normalized and (allowed_timeframes is None or normalized in allowed_timeframes)
            else primary
        )
        symbol = str(item.get("symbol") or "").strip().upper()
        if symbol and item.get("subscriptionId"):
            item["subscriptionId"] = f"bars:{symbol}:{item['timeframe']}"


def _ensure_mapping(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    if not isinstance(value, dict):
        value = {}
        payload[key] = value
    return value

