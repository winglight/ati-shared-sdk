"""Deterministic causal multi-asset alignment and spread statistics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from .feature_frame import FeatureFrameError, parse_utc_timestamp

MULTI_ASSET_ALIGN_VERSION = "feature_multi_asset_align.v1"
SYNTHETIC_SPREAD_VERSION = "feature_synthetic_spread.v1"
ROLLING_STATISTICS_VERSION = "feature_rolling_statistics.v1"


def _decimal(value: Any, *, path: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise FeatureFrameError(
            "Multi-asset numeric values must use Decimal-safe strings or integers.",
            code="multi_asset_decimal_invalid",
            path=path,
        )
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise FeatureFrameError(
            "Invalid multi-asset decimal value.",
            code="multi_asset_decimal_invalid",
            path=path,
        ) from exc
    if not parsed.is_finite():
        raise FeatureFrameError(
            "Multi-asset decimal values must be finite.",
            code="multi_asset_decimal_invalid",
            path=path,
        )
    return parsed


def _decimal_text(value: Decimal) -> str:
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in {"", "-0"} else rendered


def _rolling_decimal(value: Any, *, path: str) -> Decimal:
    """Normalize one rolling-statistics observation at the Decimal boundary.

    Synthetic-spread construction remains strict and rejects binary floats for
    weights and leg prices. Rolling statistics also serves ordinary indicator
    feature rows, whose shared runtime representation is a Python float; using
    ``str(value)`` preserves the serialized decimal value deterministically.
    """
    if isinstance(value, bool):
        raise FeatureFrameError(
            "Rolling statistics values must be numeric and cannot be boolean.",
            code="rolling_statistics_value_invalid",
            path=path,
        )
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise FeatureFrameError(
            "Invalid rolling statistics numeric value.",
            code="rolling_statistics_value_invalid",
            path=path,
        ) from exc
    if not parsed.is_finite():
        raise FeatureFrameError(
            "Rolling statistics values must be finite.",
            code="rolling_statistics_value_invalid",
            path=path,
        )
    return parsed


def causal_multi_asset_align(
    frames_by_alias: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Align frames without using data unavailable at the anchor decision clock."""

    if config.get("version") != MULTI_ASSET_ALIGN_VERSION:
        raise FeatureFrameError(
            "Unsupported multi-asset alignment version.",
            code="multi_asset_align_version_unsupported",
            path="config.version",
        )
    if config.get("direction", "backward") != "backward":
        raise FeatureFrameError(
            "Only backward multi-asset alignment is causal.",
            code="multi_asset_align_direction_invalid",
            path="config.direction",
        )
    anchor_alias = str(config.get("anchorInput") or "").strip()
    aliases = [str(alias).strip() for alias in frames_by_alias]
    if not anchor_alias or anchor_alias not in frames_by_alias:
        raise FeatureFrameError(
            "anchorInput must identify one supplied frame alias.",
            code="multi_asset_anchor_invalid",
            path="config.anchorInput",
        )
    if len(aliases) < 2 or any(not alias for alias in aliases):
        raise FeatureFrameError(
            "Multi-asset alignment requires at least two stable aliases.",
            code="multi_asset_aliases_invalid",
            path="inputs.framesByAlias",
        )
    if len(set(aliases)) != len(aliases):
        raise FeatureFrameError(
            "Multi-asset frame aliases must be unique.",
            code="multi_asset_aliases_invalid",
            path="inputs.framesByAlias",
        )
    event_field = str(config.get("eventTimeField") or "eventTime")
    available_field = str(config.get("availableAtField") or "availableAt")
    on_missing = str(config.get("onMissing") or "error").strip().lower()
    if on_missing not in {"error", "drop", "null"}:
        raise FeatureFrameError(
            "onMissing must be error, drop, or null.",
            code="multi_asset_missing_policy_invalid",
            path="config.onMissing",
        )
    raw_freshness = config.get("freshnessLimitSeconds") or {}
    if not isinstance(raw_freshness, Mapping):
        raise FeatureFrameError(
            "freshnessLimitSeconds must map aliases to positive seconds.",
            code="multi_asset_freshness_invalid",
            path="config.freshnessLimitSeconds",
        )
    freshness: dict[str, Decimal] = {}
    for alias, raw_limit in raw_freshness.items():
        normalized_alias = str(alias).strip()
        limit = _decimal(raw_limit, path=f"config.freshnessLimitSeconds.{normalized_alias}")
        if limit <= 0:
            raise FeatureFrameError(
                "freshness limits must be greater than zero.",
                code="multi_asset_freshness_invalid",
                path=f"config.freshnessLimitSeconds.{normalized_alias}",
            )
        freshness[normalized_alias] = limit

    indexed: dict[str, list[tuple[Any, Any, dict[str, Any]]]] = {}
    for alias in aliases:
        observations: list[tuple[Any, Any, dict[str, Any]]] = []
        seen: set[tuple[Any, Any]] = set()
        for row_index, raw_row in enumerate(frames_by_alias[alias]):
            row = dict(raw_row)
            event_time = parse_utc_timestamp(
                row.get(event_field),
                path=f"inputs.{alias}[{row_index}].{event_field}",
            )
            available_at = parse_utc_timestamp(
                row.get(available_field),
                path=f"inputs.{alias}[{row_index}].{available_field}",
            )
            if available_at < event_time:
                raise FeatureFrameError(
                    "availableAt must not be earlier than eventTime.",
                    code="multi_asset_clock_invalid",
                    path=f"inputs.{alias}[{row_index}]",
                )
            identity = (event_time, available_at)
            if identity in seen:
                raise FeatureFrameError(
                    "Duplicate multi-asset observation clock.",
                    code="multi_asset_duplicate_clock",
                    path=f"inputs.{alias}[{row_index}]",
                )
            seen.add(identity)
            observations.append((event_time, available_at, row))
        indexed[alias] = sorted(observations, key=lambda item: (item[0], item[1]))

    output: list[dict[str, Any]] = []
    for anchor_index, (anchor_event, anchor_available, anchor_row) in enumerate(indexed[anchor_alias]):
        matched: dict[str, dict[str, Any] | None] = {anchor_alias: dict(anchor_row)}
        missing_aliases: list[str] = []
        stale_aliases: list[str] = []
        for alias in sorted(item for item in aliases if item != anchor_alias):
            match: tuple[Any, Any, dict[str, Any]] | None = None
            for observation in reversed(indexed[alias]):
                if observation[0] <= anchor_event and observation[1] <= anchor_available:
                    match = observation
                    break
            if match is None:
                missing_aliases.append(alias)
                matched[alias] = None
                continue
            limit = freshness.get(alias)
            age_seconds = Decimal(str((anchor_available - match[1]).total_seconds()))
            if limit is not None and age_seconds > limit:
                stale_aliases.append(alias)
                matched[alias] = None
                continue
            matched[alias] = dict(match[2])
        unavailable = sorted({*missing_aliases, *stale_aliases})
        if unavailable and on_missing == "error":
            raise FeatureFrameError(
                f"Missing or stale aligned observations: {', '.join(unavailable)}.",
                code="multi_asset_observation_unavailable",
                path=f"anchor[{anchor_index}]",
            )
        if unavailable and on_missing == "drop":
            continue
        output.append(
            {
                # This row is evaluated on the anchor observation's clock.
                # Preserve its canonical bar fields at the top level so
                # downstream decisions retain timestamp, symbol, timeframe,
                # and executable price alongside the nested leg payloads.
                **anchor_row,
                "eventTime": anchor_row.get(event_field),
                "availableAt": anchor_row.get(available_field),
                "anchorAlias": anchor_alias,
                "inputs": {alias: matched.get(alias) for alias in sorted(aliases)},
                "missingAliases": missing_aliases,
                "staleAliases": stale_aliases,
            }
        )
    return output


def compute_synthetic_spread(
    aligned_rows: Sequence[Mapping[str, Any]],
    *,
    config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    if config.get("version") != SYNTHETIC_SPREAD_VERSION:
        raise FeatureFrameError(
            "Unsupported synthetic spread version.",
            code="synthetic_spread_version_unsupported",
            path="config.version",
        )
    legs = config.get("legs")
    if not isinstance(legs, Sequence) or isinstance(legs, (str, bytes)) or len(legs) < 2:
        raise FeatureFrameError(
            "Synthetic spread requires at least two explicit legs.",
            code="synthetic_spread_legs_invalid",
            path="config.legs",
        )
    compiled_legs: list[tuple[str, str, Decimal]] = []
    for index, raw_leg in enumerate(legs):
        if not isinstance(raw_leg, Mapping):
            raise FeatureFrameError(
                "Synthetic spread legs must be objects.",
                code="synthetic_spread_legs_invalid",
                path=f"config.legs[{index}]",
            )
        alias = str(raw_leg.get("inputAlias") or "").strip()
        price_field = str(raw_leg.get("priceField") or "close").strip()
        weight = _decimal(raw_leg.get("weightDecimal"), path=f"config.legs[{index}].weightDecimal")
        if not alias or not price_field or weight == 0:
            raise FeatureFrameError(
                "Synthetic spread legs require alias, priceField, and non-zero weight.",
                code="synthetic_spread_legs_invalid",
                path=f"config.legs[{index}]",
            )
        compiled_legs.append((alias, price_field, weight))
    aliases = [item[0] for item in compiled_legs]
    if len(set(aliases)) != len(aliases):
        raise FeatureFrameError(
            "Synthetic spread leg aliases must be unique.",
            code="synthetic_spread_legs_invalid",
            path="config.legs",
        )

    output: list[dict[str, Any]] = []
    for row_index, raw_row in enumerate(aligned_rows):
        row = dict(raw_row)
        inputs = row.get("inputs")
        if not isinstance(inputs, Mapping):
            raise FeatureFrameError(
                "Synthetic spread input must be an aligned row.",
                code="synthetic_spread_input_invalid",
                path=f"rows[{row_index}].inputs",
            )
        contributions: list[dict[str, str]] = []
        spread = Decimal("0")
        unavailable = False
        for alias, price_field, weight in compiled_legs:
            observation = inputs.get(alias)
            if not isinstance(observation, Mapping) or observation.get(price_field) is None:
                unavailable = True
                break
            price = _decimal(
                observation.get(price_field),
                path=f"rows[{row_index}].inputs.{alias}.{price_field}",
            )
            weighted = price * weight
            spread += weighted
            contributions.append(
                {
                    "inputAlias": alias,
                    "priceDecimal": _decimal_text(price),
                    "weightDecimal": _decimal_text(weight),
                    "contributionDecimal": _decimal_text(weighted),
                }
            )
        if unavailable:
            if str(config.get("onMissing") or "error") == "drop":
                continue
            raise FeatureFrameError(
                "Synthetic spread leg price is unavailable.",
                code="synthetic_spread_price_unavailable",
                path=f"rows[{row_index}]",
            )
        output.append(
            {
                **row,
                "spreadDecimal": _decimal_text(spread),
                "spreadLegs": contributions,
            }
        )
    return output


def compute_rolling_statistics(
    rows: Sequence[Mapping[str, Any]],
    *,
    config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    if config.get("version") != ROLLING_STATISTICS_VERSION:
        raise FeatureFrameError(
            "Unsupported rolling statistics version.",
            code="rolling_statistics_version_unsupported",
            path="config.version",
        )
    window = int(config.get("window") or 0)
    minimum_periods = int(config.get("minimumPeriods") or window)
    if window < 2 or minimum_periods < 2 or minimum_periods > window:
        raise FeatureFrameError(
            "rolling statistics require 2 <= minimumPeriods <= window.",
            code="rolling_statistics_window_invalid",
            path="config.window",
        )
    value_field = str(config.get("valueField") or "spreadDecimal").strip()
    values: list[Decimal | None] = []
    output: list[dict[str, Any]] = []
    with localcontext() as context:
        context.prec = 34
        for index, raw_row in enumerate(rows):
            raw_value = raw_row.get(value_field)
            value = (
                None
                if raw_value is None
                else _rolling_decimal(raw_value, path=f"rows[{index}].{value_field}")
            )
            values.append(value)
            window_values = values[max(0, len(values) - window) :]
            sample = [item for item in window_values if item is not None]
            mean: Decimal | None = None
            standard_deviation: Decimal | None = None
            zscore: Decimal | None = None
            if len(sample) >= minimum_periods:
                mean = sum(sample, Decimal("0")) / Decimal(len(sample))
                variance = sum(
                    ((item - mean) ** 2 for item in sample),
                    Decimal("0"),
                ) / Decimal(len(sample))
                standard_deviation = variance.sqrt()
                if value is not None and standard_deviation != 0:
                    zscore = (value - mean) / standard_deviation
            output.append(
                {
                    **dict(raw_row),
                    "rollingWindowCount": len(sample),
                    "rollingMeanDecimal": None if mean is None else _decimal_text(mean),
                    "rollingStdDevDecimal": (
                        None if standard_deviation is None else _decimal_text(standard_deviation)
                    ),
                    "zScoreDecimal": None if zscore is None else _decimal_text(zscore),
                }
            )
    return output
