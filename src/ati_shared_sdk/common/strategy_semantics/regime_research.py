"""Outcome-independent common eligibility for controlled regime comparisons."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any, Mapping, Sequence

GROUPS = ("baseline", "vr_acf", "dfa", "combined")


def compare_regime_filters(feature_rows: Sequence[Mapping[str, Any]], evidence_fields: Sequence[str], signal_groups: Mapping[str, Sequence[bool]]) -> dict[str, Any]:
    """Apply identical eligibility to every group; never inspect trade returns.

    Inputs are actual computation output rows and aligned, explicitly supplied
    boolean signal masks. The raw baseline is retained only as a supplement.
    The function does not invent trading thresholds or optimize them.
    """
    if not evidence_fields or len(set(evidence_fields)) != len(evidence_fields):
        raise ValueError("evidenceFields: expected unique nonempty evidence fields")
    if set(signal_groups) != set(GROUPS):
        raise ValueError("signalGroups: expected baseline, vr_acf, dfa, combined")
    for group, signals in signal_groups.items():
        if not isinstance(signals, (list, tuple)) or len(signals) != len(feature_rows) or any(type(value) is not bool for value in signals):
            raise ValueError(f"signalGroups.{group}: expected one boolean per bar")
    mask, excluded = [], Counter()
    for index, row in enumerate(feature_rows):
        reasons = set()
        def parse_time(value):
            try:
                parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
            except (ValueError, TypeError, OverflowError):
                return None
        decision = parse_time(row.get("decisionTime", row.get("barEnd", row.get("end"))))
        if decision is None:
            raise ValueError(f"featureRows[{index}].decisionTime: explicit aware decisionTime or bar end is required")
        for field in evidence_fields:
            evidence = row.get(field)
            if not isinstance(evidence, Mapping):
                raise ValueError(f"featureRows[{index}].{field}: missing computation evidence")
            if evidence.get("status") != "valid" or evidence.get("value") is None:
                reasons.update(evidence.get("reasons") or [evidence.get("reason") or "invalid_indicator"])
            available = parse_time(evidence.get("availableAt"))
            if available is None:
                reasons.add("missing_availability")
            elif available > decision:
                reasons.add("not_yet_available")
        mask.append(not reasons)
        excluded.update(reasons)
    return {
        "contractVersion": "regime_comparison.v1",
        "totalBars": len(mask), "commonEligibleBars": sum(mask),
        "excludedBars": len(mask) - sum(mask), "exclusionsByReason": dict(sorted(excluded.items())),
        "reasonCountsMayOverlap": True, "eligibleMask": mask,
        "actualSignalCounts": {group: sum(eligible and signal for eligible, signal in zip(mask, signals)) for group, signals in signal_groups.items()},
        "rawUnfilteredBaselineSignalCount": sum(signal_groups["baseline"]),
        "evidenceFields": list(evidence_fields),
        "decisionTimePolicy": "row.decisionTime_or_barEnd_or_end",
    }
