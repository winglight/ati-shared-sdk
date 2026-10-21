"""Fail-closed scalar ML inference primitives for the local strategy runtime."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence


class MlModelRuntimeError(ValueError):
    """Raised when a frozen model or policy cannot be executed exactly."""


def score_logistic_model_scalar(
    model: Mapping[str, Any],
    feature_values: Sequence[float],
    *,
    feature_names: Sequence[str],
) -> float:
    """Score one row without NumPy or a batch-training dependency."""

    if (
        model.get("schemaVersion") != "ati-logistic-model.v1"
        or model.get("algorithm") != "LOGISTIC_REGRESSION_GRADIENT_DESCENT"
        or list(model.get("featureNames") or []) != list(feature_names)
    ):
        raise MlModelRuntimeError("local_logistic_model_contract_invalid")
    weights = model.get("weights")
    normalization = model.get("normalization")
    means = normalization.get("mean") if isinstance(normalization, Mapping) else None
    scales = normalization.get("scale") if isinstance(normalization, Mapping) else None
    if (
        not isinstance(weights, list)
        or not isinstance(means, list)
        or not isinstance(scales, list)
        or not (
            len(feature_values)
            == len(feature_names)
            == len(weights)
            == len(means)
            == len(scales)
        )
    ):
        raise MlModelRuntimeError("local_logistic_model_shape_invalid")
    try:
        intercept = float(model["intercept"])
        raw = [float(item) for item in feature_values]
        numeric_weights = [float(item) for item in weights]
        numeric_means = [float(item) for item in means]
        numeric_scales = [float(item) for item in scales]
    except (KeyError, TypeError, ValueError) as exc:
        raise MlModelRuntimeError("local_logistic_model_value_invalid") from exc
    if (
        not all(
            math.isfinite(item)
            for item in (
                intercept,
                *raw,
                *numeric_weights,
                *numeric_means,
                *numeric_scales,
            )
        )
        or any(item <= 0 for item in numeric_scales)
    ):
        raise MlModelRuntimeError("local_logistic_model_value_invalid")
    logit = intercept + math.fsum(
        weight * ((value - mean) / scale)
        for value, weight, mean, scale in zip(
            raw,
            numeric_weights,
            numeric_means,
            numeric_scales,
            strict=True,
        )
    )
    if logit >= 0:
        exponent = math.exp(-logit)
        return 1.0 / (1.0 + exponent)
    exponent = math.exp(logit)
    return exponent / (1.0 + exponent)


def map_candidate_filter_decision(
    policy: Mapping[str, Any], score: float
) -> str:
    """Apply the frozen Candidate Filter decision contract to one score."""

    if (
        policy.get("schemaVersion") != "ml-decision-policy.v1"
        or policy.get("decisionContract") != "CANDIDATE_FILTER"
        or not math.isfinite(score)
    ):
        raise MlModelRuntimeError("local_candidate_filter_policy_invalid")
    mapping = policy.get("mapping")
    try:
        accept = float(mapping["acceptWhen"]["gte"])
        veto = float(mapping["vetoWhen"]["lt"])
        uncertain = str(mapping["uncertainAction"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MlModelRuntimeError("local_candidate_filter_policy_invalid") from exc
    if not 0 <= veto < accept <= 1 or uncertain not in {"ACCEPT", "VETO"}:
        raise MlModelRuntimeError("local_candidate_filter_policy_invalid")
    if score >= accept:
        return "ACCEPT"
    if score < veto:
        return "VETO"
    return uncertain


def map_signal_score_decision(policy: Mapping[str, Any], score: float) -> str:
    """Map one frozen probability score to a standard signal action.

    ``SIGNAL_SCORE`` is a direct strategy contract, not a Candidate Filter.
    The model therefore produces the strategy's BUY/SELL intent (or no signal)
    while Risk, Exit Engine, Order, and Broker authority remain external.
    """

    if (
        policy.get("schemaVersion") != "ml-decision-policy.v1"
        or policy.get("decisionContract") != "SIGNAL_SCORE"
        or not math.isfinite(score)
    ):
        raise MlModelRuntimeError("local_signal_score_policy_invalid")
    mapping = policy.get("mapping")
    try:
        long_threshold = float(mapping["longWhen"]["gte"])
        short_threshold = float(mapping["shortWhen"]["lte"])
        otherwise = str(mapping["otherwise"])
        missing = str(mapping["missingInputAction"])
        load_failure = str(mapping["modelLoadFailureAction"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MlModelRuntimeError("local_signal_score_policy_invalid") from exc
    if (
        not 0 <= short_threshold < long_threshold <= 1
        or otherwise != "NO_SCORE"
        or missing not in {"NO_SCORE", "BYPASS_MODEL"}
        or load_failure not in {"NO_SCORE", "BYPASS_MODEL"}
    ):
        raise MlModelRuntimeError("local_signal_score_policy_invalid")
    if score >= long_threshold:
        return "BUY"
    if score <= short_threshold:
        return "SELL"
    return "NO_SCORE"


def score_discrete_target_position_policy(
    model: Mapping[str, Any],
    feature_values: Sequence[float],
    *,
    feature_names: Sequence[str],
) -> tuple[int, float, list[float]]:
    """Evaluate a frozen discrete offline-RL policy without trading authority."""

    if (
        model.get("schemaVersion") != "ati-discrete-target-position-policy.v1"
        or model.get("algorithm")
        not in {"LINEAR_DISCRETE_IQL_V1", "LINEAR_DISCRETE_CQL_V1"}
        or list(model.get("featureNames") or []) != list(feature_names)
        or model.get("actions") != [-1, 0, 1]
    ):
        raise MlModelRuntimeError("local_target_position_model_contract_invalid")
    normalization = model.get("normalization")
    policy = model.get("policy")
    means = normalization.get("mean") if isinstance(normalization, Mapping) else None
    scales = normalization.get("scale") if isinstance(normalization, Mapping) else None
    weights = policy.get("weights") if isinstance(policy, Mapping) else None
    bias = policy.get("bias") if isinstance(policy, Mapping) else None
    width = len(feature_values)
    if (
        not isinstance(means, list)
        or not isinstance(scales, list)
        or not isinstance(weights, list)
        or len(weights) != 3
        or not isinstance(bias, list)
        or len(bias) != 3
        or width != len(means)
        or width != len(scales)
        or any(not isinstance(row, list) or len(row) != width for row in weights)
    ):
        raise MlModelRuntimeError("local_target_position_model_shape_invalid")
    try:
        raw = [float(item) for item in feature_values]
        numeric_means = [float(item) for item in means]
        numeric_scales = [float(item) for item in scales]
        numeric_weights = [[float(item) for item in row] for row in weights]
        numeric_bias = [float(item) for item in bias]
    except (TypeError, ValueError) as exc:
        raise MlModelRuntimeError("local_target_position_model_value_invalid") from exc
    flattened = (
        *raw,
        *numeric_means,
        *numeric_scales,
        *numeric_bias,
        *(item for row in numeric_weights for item in row),
    )
    if not all(math.isfinite(item) for item in flattened) or any(
        item <= 0 for item in numeric_scales
    ):
        raise MlModelRuntimeError("local_target_position_model_value_invalid")
    normalized = [
        (value - mean) / scale
        for value, mean, scale in zip(
            raw, numeric_means, numeric_scales, strict=True
        )
    ]
    logits = [
        offset
        + math.fsum(
            weight * value
            for weight, value in zip(row, normalized, strict=True)
        )
        for row, offset in zip(numeric_weights, numeric_bias, strict=True)
    ]
    maximum = max(logits)
    exponentials = [math.exp(max(-50.0, min(50.0, item - maximum))) for item in logits]
    denominator = math.fsum(exponentials)
    if not math.isfinite(denominator) or denominator <= 0:
        raise MlModelRuntimeError("local_target_position_probability_invalid")
    probabilities = [item / denominator for item in exponentials]
    selected_index = max(range(3), key=probabilities.__getitem__)
    return (-1, 0, 1)[selected_index], probabilities[selected_index], probabilities


def map_target_position_decision(
    policy: Mapping[str, Any], target_position: int
) -> int:
    """Validate a policy proposal; invalid values fail closed to flat."""

    mapping = policy.get("mapping")
    if (
        policy.get("schemaVersion") != "ml-decision-policy.v1"
        or policy.get("decisionContract") != "TARGET_POSITION"
        or not isinstance(mapping, Mapping)
        or mapping.get("allowedPositions") != [-1, 0, 1]
        or mapping.get("invalidAction") != "FLAT"
        or mapping.get("missingInputAction") != "FLAT"
        or mapping.get("modelLoadFailureAction") != "FLAT"
        or mapping.get("orderAuthority") != "NONE"
    ):
        raise MlModelRuntimeError("local_target_position_policy_invalid")
    if isinstance(target_position, bool) or target_position not in {-1, 0, 1}:
        return 0
    return int(target_position)


__all__ = [
    "MlModelRuntimeError",
    "map_candidate_filter_decision",
    "map_signal_score_decision",
    "map_target_position_decision",
    "score_discrete_target_position_policy",
    "target_position_observation_members",
    "score_logistic_model_scalar",
]


def target_position_observation_members(model: Mapping[str, Any]) -> list[str]:
    """Decode the frozen lag-major input contract into raw registry members.

    Position is runtime context, and lag suffixes are model-input coordinates;
    neither may be handed to the raw market feature registry as a feature ID.
    Reject inconsistent lag blocks rather than guessing or stripping any name.
    """
    names = model.get("featureNames")
    lookback = model.get("observationLookbackBars")
    if (not isinstance(names, list) or not names or
            any(not isinstance(name,str) or not name for name in names) or
            isinstance(lookback,bool) or not isinstance(lookback,int) or lookback < 1 or
            len(names) % lookback or len(names) // lookback < 2):
        raise MlModelRuntimeError("local_target_position_observation_contract_invalid")
    width = len(names) // lookback - 1
    suffix = f"@t-{lookback-1}"
    if any(not name.endswith(suffix) for name in names[:width]):
        raise MlModelRuntimeError("local_target_position_observation_contract_invalid")
    members = [name[:-len(suffix)] for name in names[:width]]
    if any(not name or name == "current_position" for name in members) or len(set(members)) != len(members):
        raise MlModelRuntimeError("local_target_position_observation_contract_invalid")
    expected = [name for lag in range(lookback-1,-1,-1)
                for name in [*(f"{member}@t-{lag}" for member in members),f"current_position@t-{lag}"]]
    if names != expected:
        raise MlModelRuntimeError("local_target_position_observation_contract_invalid")
    return members
