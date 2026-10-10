"""Versioned, deterministic market-state statistics and their numerical contract.

These kernels accept returns in chronological order.  Price continuity, bar closure,
availability and output lag are handled by the runtime; no kernel drops bad samples
or silently rewrites a user formula.  Public parameters are deliberately strict.

``regime_numeric_policy_v1`` freezes the following choices:
* IEEE-754 binary64; compensated ``math.fsum`` for reductions, Neumaier prefixes.
* Stable returns use log1p of a relative difference for prices within a factor of
  two, otherwise a difference of logs (never an unbounded price quotient).
* Statistics subtract the first return, scale by the largest absolute difference,
  and then remove the full-window mean.  Thus any representable, nonconstant small
  variation is retained, without a fixed epsilon or squared-value underflow.
* Exact constant returns have zero variance.  No small negative square is repaired:
  residual and variance sums are sums of explicit nonnegative squares.
* DFA fluctuations are unreliable at or below 64*ulp(1)*max(abs(profile)) in
  normalized profile units.  This scale-relative threshold is never added to F.
* DFA R-squared is unmodified, null for constant log fluctuations; a value below
  0.8 is an advisory warning, never an eligibility gate.  Slopes are never clipped.

VR/ACF are O(N), DFA O(N*K), with bounded O(N+K) working storage.  Each reduction is
recomputed on the bounded window to avoid accumulated incremental drift.
"""

from __future__ import annotations

import hashlib
import json
import math
from numbers import Real
from typing import Any, Mapping, Sequence

CONTRACT_VERSION = "regime_indicators.v1"
RETURN_DEFINITION = "log_close_difference_v1"
NUMERIC_POLICY = "regime_numeric_policy_v1"
ALGORITHM_VERSION = "1.0.0"
VR_NAME = "variance_ratio_population_v1"
ACF_NAME = "autocorrelation_common_mean_v1"
DFA_NAME = "hurst_dfa1_returns_v1"
REGIME_NAMES = (VR_NAME, ACF_NAME, DFA_NAME)
DEFAULT_SCALES = (8, 12, 20, 30)
MAX_HISTORY = 10_000
MAX_SCALES = 16
DFA_RESIDUAL_ULPS = 64
DFA_LOW_R2_WARNING = 0.8
NUMERIC_POLICY_DEFINITION = {
    "version": NUMERIC_POLICY,
    "arithmetic": "IEEE-754 binary64",
    "reductions": "math.fsum; Neumaier compensated prefix and sliding sums",
    "centering": "Subtract first sample, scale by max absolute difference, then full-window mean",
    "variance": "Population (ddof=0), explicit nonnegative squared deviations",
    "zeroVariance": "Exactly constant representable inputs only; no absolute epsilon",
    "logRatio": "log1p(relative difference) within factor two, otherwise difference of logs",
    "dfaResidualFloor": "64 * ulp(1.0) * max(abs(normalized profile))",
    "negativeResidualPolicy": "No subtraction-based squared residuals and no epsilon repair",
    "dfaFit": "All configured scales, equal weight, intercept, no slope or R2 clipping",
    "lowR2AdvisoryThreshold": DFA_LOW_R2_WARNING,
}

_ALIASES = {
    "vr": VR_NAME,
    "variance_ratio": VR_NAME,
    "acf": ACF_NAME,
    "autocorrelation": ACF_NAME,
    "hurst_dfa1": DFA_NAME,
}
REASON_PRIORITY = (
    "non_finite_input", "non_positive_price", "previous_price_invalid",
    "missing_input", "discontinuity_reset", "insufficient_history",
    "zero_variance", "invalid_fluctuation", "numeric_failure",
)


class RegimeParameterError(ValueError):
    """Stable machine-readable request failure, including the offending path."""

    def __init__(self, path: str, code: str, message: str) -> None:
        self.path, self.code = path, code
        super().__init__(f"{path}: {message} [{code}]")

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "code": self.code, "message": str(self)}


def canonical_regime_name(name: str) -> str:
    if not isinstance(name, str):
        raise RegimeParameterError("name", "invalid_type", "expected indicator name")
    canonical = _ALIASES.get(name, name)
    if canonical not in REGIME_NAMES:
        raise RegimeParameterError("name", "unknown_indicator_version", name)
    return canonical


def _integer(value: Any, path: str, minimum: int, maximum: int) -> int:
    if type(value) is not int:
        raise RegimeParameterError(path, "invalid_type", "expected an integer (not bool or float)")
    if not minimum <= value <= maximum:
        raise RegimeParameterError(path, "out_of_range", f"expected {minimum} <= value <= {maximum}")
    return value


def normalize_regime_params(name: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Normalize semantic defaults; reject unknown fields, versions and coercions."""
    name = canonical_regime_name(name)
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise RegimeParameterError("parameters", "invalid_type", "expected an object")
    common = {"n", "lagBars", "sessionBoundary", "unexpectedGapPolicy", "numericPolicy"}
    specific = {VR_NAME: "q", ACF_NAME: "lag", DFA_NAME: "scales"}[name]
    unknown = set(params) - common - {specific}
    if unknown:
        field = sorted(unknown, key=str)[0]
        raise RegimeParameterError(f"parameters.{field}", "unknown_field", "unsupported parameter")
    d = _integer(params.get("lagBars", 0), "parameters.lagBars", 0, MAX_HISTORY - 5)
    n = _integer(params.get("n", 120), "parameters.n", 4, MAX_HISTORY - 1 - d)
    result: dict[str, Any] = {
        "n": n,
        "lagBars": d,
        "sessionBoundary": params.get("sessionBoundary", "reset"),
        "unexpectedGapPolicy": params.get("unexpectedGapPolicy", "reset"),
        "numericPolicy": params.get("numericPolicy", NUMERIC_POLICY),
    }
    for field, choices in (
        ("sessionBoundary", ("reset", "carry")),
        ("unexpectedGapPolicy", ("reset",)),
        ("numericPolicy", (NUMERIC_POLICY,)),
    ):
        if type(result[field]) is not str or result[field] not in choices:
            raise RegimeParameterError(f"parameters.{field}", "unsupported_value", f"expected one of {choices}")
    if name == VR_NAME:
        result["q"] = _integer(params.get("q", 8), "parameters.q", 1, n - 1)
    elif name == ACF_NAME:
        result["lag"] = _integer(params.get("lag", 3), "parameters.lag", 1, n - 2)
    else:
        scales = params.get("scales", list(DEFAULT_SCALES))
        if not isinstance(scales, (list, tuple)):
            raise RegimeParameterError("parameters.scales", "invalid_type", "expected an integer array")
        if not 4 <= len(scales) <= MAX_SCALES:
            raise RegimeParameterError("parameters.scales", "out_of_range", f"expected 4 to {MAX_SCALES} scales")
        result["scales"] = [
            _integer(s, f"parameters.scales[{i}]", 4, n // 4)
            for i, s in enumerate(scales)
        ]
        if any(a >= b for a, b in zip(result["scales"], result["scales"][1:])):
            raise RegimeParameterError("parameters.scales", "invalid_order", "scales must be distinct and strictly increasing")
    return result


def semantic_parameter_hash(
    name: str, params: Mapping[str, Any] | None = None,
    data_config: Mapping[str, Any] | None = None,
) -> str:
    """Hash only semantic configuration, never a display label or SDK build ID."""
    payload = {
        "contractVersion": CONTRACT_VERSION,
        "name": canonical_regime_name(name),
        "algorithmVersion": ALGORITHM_VERSION,
        "returnDefinition": RETURN_DEFINITION,
        "parameters": normalize_regime_params(name, params),
        "dataConfig": dict(data_config or {}),
    }
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RegimeParameterError("dataConfig", "invalid_json", "expected finite JSON data") from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _scalar(value: float | None, reason: str | None = None) -> dict[str, Any]:
    return {"value": value, "reason": reason}


def safe_ln(value: Any) -> dict[str, Any]:
    """Safe natural logarithm shared by ln/log, preserving null and domain errors."""
    if value is None:
        return _scalar(None, "missing_input")
    if isinstance(value, bool) or not isinstance(value, Real):
        return _scalar(None, "invalid_input_type")
    number = _finite_number(value)
    if number is None:
        return _scalar(None, "non_finite_input")
    if number <= 0:
        return _scalar(None, "domain_error")
    try:
        result = math.log(number)
    except (ValueError, OverflowError):
        return _scalar(None, "numeric_failure")
    return _scalar(result) if math.isfinite(result) else _scalar(None, "numeric_failure")


def stable_log_return(previous: Any, current: Any) -> dict[str, Any]:
    """Compute ln(current/previous) without unsafe ratios or cancellation.

    The caller distinguishes an initial missing previous price from one explicitly
    cleared by invalid data; pass a non-positive/non-finite sentinel in the latter
    case, or set the runtime reason to ``previous_price_invalid``.
    """
    if current is None:
        return _scalar(None, "missing_input")
    price = _finite_number(current)
    if price is None:
        return _scalar(None, "non_finite_input")
    if price <= 0:
        return _scalar(None, "non_positive_price")
    if previous is None:
        return _scalar(None, "insufficient_history")
    prior = _finite_number(previous)
    if prior is None or prior <= 0:
        return _scalar(None, "previous_price_invalid")
    try:
        # Difference of two positive finite numbers cannot overflow.  The
        # comparison selects a bounded relative difference and handles subnormals.
        delta = price - prior
        if -0.5 * prior <= delta <= prior:
            result = math.log1p(delta / prior)
        else:
            result = math.log(price) - math.log(prior)
    except (ValueError, OverflowError, ZeroDivisionError):
        return _scalar(None, "numeric_failure")
    return _scalar(result) if math.isfinite(result) else _scalar(None, "numeric_failure")


def _center_scaled(values: Sequence[float]) -> tuple[list[float], float]:
    """Center in variation units, preserving tiny nonzero variation around drift."""
    origin = values[0]
    differences = [value - origin for value in values]
    if not all(math.isfinite(value) for value in differences):
        # Extreme opposite-sign inputs can overflow subtraction.  Their ratios
        # remain meaningful, but absolute DFA F may still be unrepresentable.
        magnitude = max(abs(value) for value in values)
        differences = [value / magnitude - origin / magnitude for value in values]
        mean = math.fsum(differences) / len(values)
        return [value - mean for value in differences], magnitude
    scale = max(abs(value) for value in differences)
    if scale == 0:
        return [0.0] * len(values), 0.0
    scaled = [value / scale for value in differences]
    mean = math.fsum(scaled) / len(scaled)
    return [value - mean for value in scaled], scale


def _prefix_sums(values: Sequence[float]) -> list[float]:
    total = correction = 0.0
    result = []
    for value in values:
        updated = total + value
        if abs(total) >= abs(value):
            correction += (total - updated) + value
        else:
            correction += (value - updated) + total
        total = updated
        result.append(total + correction)
    return result


def _dfa_scale_statistics(profile: Sequence[float], scale: int) -> dict[str, Any]:
    """DFA segmentation primitive, also testable on internal small fixtures."""
    n = len(profile)
    m = n // scale
    starts = list(range(0, m * scale, scale)) + [n - v * scale for v in range(1, m + 1)]
    local_mean = (scale - 1) / 2.0
    local_x = [u - local_mean for u in range(scale)]
    sxx = math.fsum(x * x for x in local_x)
    mses: list[float] = []
    for start in starts:
        segment = profile[start:start + scale]
        origin = segment[0]
        shifted = [value - origin for value in segment]
        mean = math.fsum(shifted) / scale
        centered = [value - mean for value in shifted]
        slope = math.fsum(x * y for x, y in zip(local_x, centered)) / sxx
        mses.append(math.fsum((y - slope * x) ** 2 for x, y in zip(local_x, centered)) / scale)
    fluctuation = math.sqrt(math.fsum(mses) / (2 * m))
    return {
        "scale": scale, "segmentsPerDirection": m, "segmentCount": 2 * m,
        "forwardStarts": starts[:m], "reverseStarts": starts[m:],
        "segmentMSE": mses, "fluctuation": fluctuation,
    }


def _ols_equal_weight(x: Sequence[float], y: Sequence[float]) -> tuple[float, float | None]:
    mean_x, mean_y = math.fsum(x) / len(x), math.fsum(y) / len(y)
    dx, dy = [v - mean_x for v in x], [v - mean_y for v in y]
    slope = math.fsum(a * b for a, b in zip(dx, dy)) / math.fsum(a * a for a in dx)
    total = math.fsum(b * b for b in dy)
    residual = math.fsum((b - slope * a) ** 2 for a, b in zip(dx, dy))
    return slope, None if total == 0 else 1.0 - residual / total


def _ordered_reasons(reasons: Sequence[str]) -> list[str]:
    unique = set(reasons)
    return [reason for reason in REASON_PRIORITY if reason in unique] + sorted(unique - set(REASON_PRIORITY))


def compute_regime_indicator(
    name: str, returns: Sequence[Any], params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute the final bounded candidate window, returning value and evidence."""
    name = canonical_regime_name(name)
    config = normalize_regime_params(name, params)
    n = config["n"]
    candidate = list(returns[-n:])
    values: list[float] = []
    reasons: list[str] = []
    valid_n = 0
    for value in candidate:
        number = _finite_number(value)
        if number is None:
            reasons.append("missing_input" if value is None else "non_finite_input")
            valid_n = 0
        else:
            values.append(number)
            valid_n += 1
    if len(candidate) < n:
        reasons.append("insufficient_history")
    result: dict[str, Any] = {
        "value": None, "status": "invalid", "reason": None, "reasons": [],
        "validN": valid_n, "requiredN": n, "algorithmVersion": name,
        "implementationVersion": ALGORITHM_VERSION, "contractVersion": CONTRACT_VERSION,
        "returnDefinition": RETURN_DEFINITION, "numericPolicy": NUMERIC_POLICY,
        "warnings": [],
    }
    if name == VR_NAME:
        result.update(q=config["q"], aggregateN=max(0, valid_n - config["q"] + 1))
    elif name == ACF_NAME:
        result.update(lag=config["lag"], pairN=max(0, valid_n - config["lag"]))
    else:
        result.update(
            scaleCount=len(config["scales"]), rSquared=None,
            scales=[{
                "scale": s, "segmentsPerDirection": valid_n // s,
                "segmentCount": 2 * (valid_n // s), "fluctuation": None,
            } for s in config["scales"]],
        )
    if reasons:
        result["reasons"] = _ordered_reasons(reasons)
        result["reason"] = result["reasons"][0]
        result["status"] = "warmup" if result["reason"] == "insufficient_history" else "invalid"
        return result
    try:
        centered, scale = _center_scaled(values)
        ss = math.fsum(value * value for value in centered)
        if ss == 0:
            failure = "zero_variance"
            if name == DFA_NAME:
                for stat in result["scales"]:
                    stat["fluctuation"] = 0.0
        elif name == VR_NAME:
            q = config["q"]
            # A compensated sliding sum avoids O(N*q). Periodic recovery is
            # unnecessary: every slide retains an explicit compensation term.
            aggregates = []
            total = math.fsum(centered[:q])
            correction = 0.0
            aggregates.append(total)
            for index in range(q, n):
                for delta in (-centered[index - q], centered[index]):
                    updated = total + delta
                    if abs(total) >= abs(delta):
                        correction += (total - updated) + delta
                    else:
                        correction += (delta - updated) + total
                    total = updated
                aggregates.append(total + correction)
            avg = math.fsum(aggregates) / len(aggregates)
            vq = math.fsum((value - avg) ** 2 for value in aggregates) / len(aggregates)
            result["value"] = vq / (q * (ss / n))
            failure = None
        elif name == ACF_NAME:
            lag = config["lag"]
            result["value"] = math.fsum(centered[i] * centered[i - lag] for i in range(lag, n)) / ss
            failure = None
        else:
            profile = _prefix_sums(centered)
            floor = DFA_RESIDUAL_ULPS * math.ulp(1.0) * max(abs(value) for value in profile)
            log_fluctuations = []
            result["scales"] = []
            failure = None
            for s in config["scales"]:
                stat = _dfa_scale_statistics(profile, s)
                normalized_f = stat["fluctuation"]
                physical_f = normalized_f * scale
                reliable = math.isfinite(normalized_f) and normalized_f > floor
                # Report every prescribed scale, even when one invalidates H.
                result["scales"].append({
                    "scale": s, "segmentsPerDirection": stat["segmentsPerDirection"],
                    "segmentCount": stat["segmentCount"],
                    "fluctuation": physical_f if math.isfinite(physical_f) else None,
                })
                if not reliable or not math.isfinite(physical_f) or physical_f <= 0:
                    failure = "invalid_fluctuation"
                elif scale > 0:
                    # Removing the common ln(scale) offset preserves the OLS
                    # slope and R2 while avoiding cancellation for tiny returns.
                    log_fluctuations.append(math.log(normalized_f))
            if failure is None:
                result["value"], result["rSquared"] = _ols_equal_weight(
                    [math.log(s) for s in config["scales"]], log_fluctuations,
                )
                if result["value"] < 0 or result["value"] > 1:
                    result["warnings"].append("slope_outside_unit_interval")
                if result["rSquared"] is not None and result["rSquared"] < DFA_LOW_R2_WARNING:
                    result["warnings"].append("low_fit_r_squared")
        if failure is None and (result["value"] is None or not math.isfinite(result["value"])):
            failure = "numeric_failure"
    except (ArithmeticError, ValueError):
        failure = "numeric_failure"
    if failure:
        result.update(value=None, reason=failure, reasons=[failure])
    else:
        result.update(status="valid")
    return result


def variance_ratio_population(returns: Sequence[Any], n: int = 120, q: int = 8) -> dict[str, Any]:
    return compute_regime_indicator(VR_NAME, returns, {"n": n, "q": q})


def autocorrelation_common_mean(returns: Sequence[Any], n: int = 120, lag: int = 3) -> dict[str, Any]:
    return compute_regime_indicator(ACF_NAME, returns, {"n": n, "lag": lag})


def hurst_dfa1_returns(
    returns: Sequence[Any], n: int = 120, scales: Sequence[int] = DEFAULT_SCALES,
) -> dict[str, Any]:
    return compute_regime_indicator(DFA_NAME, returns, {"n": n, "scales": list(scales)})


_COMMON_PARAMETERS = {
    "n": {"type": "integer", "minimum": 4, "maximum": MAX_HISTORY - 1, "default": 120},
    "lagBars": {"type": "integer", "minimum": 0, "maximum": MAX_HISTORY - 5, "default": 0},
    "sessionBoundary": {"type": "string", "enum": ["reset", "carry"], "default": "reset"},
    "unexpectedGapPolicy": {"type": "string", "enum": ["reset"], "default": "reset"},
    "numericPolicy": {"type": "string", "enum": [NUMERIC_POLICY], "default": NUMERIC_POLICY},
}

REGIME_INDICATOR_DEFINITIONS = {
    name: {
        "name": name,
        "version": ALGORITHM_VERSION,
        "contractVersion": CONTRACT_VERSION,
        "returnDefinition": RETURN_DEFINITION,
        "numericPolicy": NUMERIC_POLICY,
        "numericPolicyDefinition": NUMERIC_POLICY_DEFINITION,
        "aliases": [alias for alias, canonical in _ALIASES.items() if canonical == name],
        "parameters": {
            "type": "object", "additionalProperties": False,
            "properties": {
                **_COMMON_PARAMETERS,
                **({"q": {"type": "integer", "minimum": 1, "default": 8}}
                   if name == VR_NAME else
                   {"lag": {"type": "integer", "minimum": 1, "default": 3}}
                   if name == ACF_NAME else
                   {"scales": {"type": "array", "items": {"type": "integer", "minimum": 4},
                               "minItems": 4, "maxItems": MAX_SCALES, "uniqueItems": True,
                               "default": list(DEFAULT_SCALES)}}),
            },
        },
        "constraints": ["n + 1 + lagBars <= 10000"] + (
            ["1 <= q < n"] if name == VR_NAME else ["1 <= lag <= n - 2"]
            if name == ACF_NAME else ["scales strictly increasing", "floor(n / s) >= 4 for every scale"]
        ),
        "requiredBars": "n + 1 + lagBars",
        "inputDomain": "Consecutive closed finite positive prices; shared stable log returns",
        "nullPolicy": "No partial windows, compression, forward fill, epsilon, or stale values",
        "definition": (
            "Population variance of overlapping q-return sums, centered on their own mean, divided by q times population return variance"
            if name == VR_NAME else
            "Lagged products about the full-window mean, divided by the full-window squared-deviation sum"
            if name == ACF_NAME else
            "DFA1 of demeaned returns, both segment directions, residual MSE / s, equal-scale log-log OLS"
        ),
        "outputs": ["value", "status", "reason", "reasons", "validN", "requiredN"] + (
            ["q", "aggregateN"] if name == VR_NAME else ["lag", "pairN"]
            if name == ACF_NAME else ["scaleCount", "scales", "rSquared", "warnings"]
        ),
        "example": {"n": 120, **({"q": 8} if name == VR_NAME else {"lag": 3}
                                  if name == ACF_NAME else {"scales": list(DEFAULT_SCALES)})},
    }
    for name in REGIME_NAMES
}
