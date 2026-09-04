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


__all__ = [
    "MlModelRuntimeError",
    "map_candidate_filter_decision",
    "map_signal_score_decision",
    "score_logistic_model_scalar",
]
