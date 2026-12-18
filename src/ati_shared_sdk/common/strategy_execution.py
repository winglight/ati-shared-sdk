"""Explicit source-strategy execution semantics, independent of account Risk.

These opt-in contracts contain only an entry's frozen price references and a
calendar cutoff or a source-required count of actually filled entries. They cannot
express account cash, loss or leverage budgets.
Absent contracts preserve existing requests and live Risk behavior.
"""
from __future__ import annotations

import math
from typing import Any, Literal, Mapping
from zoneinfo import ZoneInfo
from datetime import datetime, UTC
from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer


class OpeningRangeProtection(BaseModel):
    """Historical range-anchored bracket and close-confirmed ATR ratchet."""
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    highReference: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    lowReference: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    targetBelowRangePoints: float = Field(gt=0)
    targetRangeMultiple: float = Field(gt=0)
    activationProfitPoints: float = Field(gt=0)
    atrPeriod: int = Field(ge=1, le=1000)
    atrMultiple: float = Field(gt=0)

    @model_validator(mode="after")
    def distinct_references(self):
        if self.highReference == self.lowReference:
            raise ValueError("opening_range_protection_requires_distinct_references")
        return self


class StrategyEntryGeometry(BaseModel):
    """Opt-in source geometry; never an account Risk or live execution rule."""
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal["strategy-entry-geometry.v1"]
    invalidGeometryPolicy: Literal["skip_before_fill"]
    matchingTimeframe: Literal["1m"] | None = None
    openingRangeProtection: OpeningRangeProtection | None = None

    @model_validator(mode="after")
    def distinct_execution_contracts(self):
        if self.matchingTimeframe is not None and self.openingRangeProtection is not None:
            raise ValueError("opening_range_protection_requires_its_own_decision_clock")
        return self

    @model_serializer(mode="wrap")
    def preserve_legacy_geometry(self, handler):
        value = handler(self)
        if self.matchingTimeframe is None:
            value.pop("matchingTimeframe", None)
        if self.openingRangeProtection is None:
            value.pop("openingRangeProtection", None)
        return value


def validate_strategy_entry_geometry_ee(spec, geometry=None):
    """Validate effective ExitEngineSpec or canonical source EE (model/dict).

    Return the unique supported stop/target rules. No alternative active
    protection/state rule may change this geometry. Validate at save/freeze and
    again before fill; source validation never substitutes for native projection.
    """
    from .risk_ee_spec import resolve_ee_rule_semantic

    def get(obj, name, default=None):
        return obj.get(name, default) if isinstance(obj, Mapping) else getattr(obj, name, default)

    if get(spec, "enabled", True) is not True:
        raise ValueError("strategy_entry_geometry_disabled_ee")
    strategy = get(spec, "strategy_ee_spec", get(spec, "strategyEESpec"))
    if strategy is not None:
        layers = get(strategy, "layers")
        all_rules = [(layer, rule) for layer in ("risk", "profit", "state")
                     for rule in get(layers, layer, [])]
    else:
        all_rules = [(get(rule, "layer"), rule) for rule in get(spec, "rules", [])]
    rules = [(layer, rule) for layer, rule in all_rules if get(rule, "enabled", True)]

    def params(rule):
        return get(rule, "params", get(rule, "trigger_params", get(rule, "triggerParams", {})))

    def semantic(rule):
        return get(rule, "semantic") or resolve_ee_rule_semantic(get(rule, "type"), params(rule))

    stop = [rule for layer, rule in rules if layer == "risk" and semantic(rule) == "hard_stop.reference_price"]
    target = [rule for layer, rule in rules if layer == "profit" and semantic(rule) in {
        "take_profit.reference_price", "take_profit.rr",
    }]
    opening_range = geometry is not None and geometry.openingRangeProtection is not None
    if len(stop) != 1 or len(target) != (0 if opening_range else 1):
        raise ValueError("strategy_entry_geometry_requires_unique_reference_rules")
    if len(rules) != len(stop) + len(target):
        raise ValueError("strategy_entry_geometry_competing_rules")
    first_stop = next(rule for layer, rule in all_rules
                      if layer == "risk" and semantic(rule) == "hard_stop.reference_price")
    if first_stop is not stop[0]:
        raise ValueError("strategy_entry_geometry_conflicting_stop_reference")
    if opening_range:
        reference_rules = ((stop[0], "structureExtreme"),)
    elif semantic(target[0]) == "take_profit.reference_price":
        reference_rules = ((stop[0], "structureExtreme"), (target[0], None))
    else:
        rr = get(params(target[0]), "rr")
        try:
            valid_rr = type(rr) in (int, float) and math.isfinite(rr) and rr > 0
        except OverflowError:
            valid_rr = False
        if not valid_rr:
            raise ValueError("strategy_entry_geometry_invalid_target_rr")
        reference_rules = ((stop[0], "structureExtreme"),)
    for rule, default in reference_rules:
        values = params(rule)
        name = get(values, "reference", default)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("strategy_entry_geometry_invalid_reference_name")
    values = params(stop[0])
    offset, tick = get(values, "offsetTicks", 0), get(values, "tickSize", 0)
    try:
        valid = all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in (offset, tick))
    except OverflowError:
        valid = False
    if not valid or (offset > 0 and tick <= 0):
        raise ValueError("strategy_entry_geometry_invalid_stop_offset")
    if opening_range and offset != 0:
        raise ValueError("opening_range_protection_requires_opposite_range_stop")
    return stop[0], target[0] if target else None


def opening_range_protection_for_request(request):
    """Bind only the single-position, one-minute historical clock."""
    execution = request.execution
    geometry = getattr(execution, "strategyEntryGeometry", None)
    policy = getattr(geometry, "openingRangeProtection", None)
    if policy is None:
        return None
    if (len(request.symbols) != 1 or request.timeframe != "1m"
            or execution.fill_model.type != "next_bar_open"
            or getattr(execution.fill_model, "sameOpenReentry", False)
            or any(getattr(execution, key, None) for key in (
                "allow_pyramiding", "allowPyramiding", "sharedAccountReplay", "entryCapacitySpec",
                "dailyExecutionClock", "strategyNextOpenSchedule", "sourceExecutionContract", "cashSessionHold",
                "max_holding_bars",
            )) or any(getattr(request, key, None) for key in (
                "unified_runtime_shadow", "ml_decision_overlay", "ml_signal_score_overlay", "ml_target_position_overlay",
            ))):
        raise ValueError("opening_range_protection_requires_single_1m_next_open")
    return policy


class StrategyEntryPriceBounds(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal["strategy-entry-price-bounds.v1"]
    minSignalPath: str | None = Field(default=None, pattern=r"^referenceLevels\.[A-Za-z_][A-Za-z0-9_]*$")
    maxSignalPath: str | None = Field(default=None, pattern=r"^referenceLevels\.[A-Za-z_][A-Za-z0-9_]*$")

    @model_validator(mode="after")
    def nonempty(self):
        if self.minSignalPath is None and self.maxSignalPath is None:
            raise ValueError("strategy entry price bounds require at least one reference")
        return self

    def resolve(self, signal: Mapping[str, Any]) -> tuple[float | None, float | None]:
        refs = signal.get("referenceLevels")
        values = []
        for path in (self.minSignalPath, self.maxSignalPath):
            if path is None:
                values.append(None)
                continue
            value = refs.get(path.split(".", 1)[1]) if isinstance(refs, Mapping) else None
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("strategy entry price reference must be a finite number")
            values.append(float(value))
        lower, upper = values
        if lower is not None and upper is not None and lower > upper:
            raise ValueError("strategy entry minimum price exceeds maximum price")
        return lower, upper


class StrategySessionClose(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal["strategy-session-close.v1"]
    noEntryBeforeCloseMinutes: float = Field(ge=0, allow_inf_nan=False)
    forceCloseBeforeCloseMinutes: float = Field(ge=0, allow_inf_nan=False)
    liquidationPricePolicy: Literal["deadline_bar_open", "deadline_bar_close"] | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_price_policy_absence(self, handler):
        result = handler(self)
        if self.liquidationPricePolicy is None:
            result.pop("liquidationPricePolicy", None)
        return result

    @model_validator(mode="after")
    def ordered_cutoffs(self):
        if self.noEntryBeforeCloseMinutes < self.forceCloseBeforeCloseMinutes:
            raise ValueError("noEntryBeforeCloseMinutes must be >= forceCloseBeforeCloseMinutes")
        return self


class StrategyEntryCountLimit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal["strategy-entry-count-limit.v1"]
    maxFilledEntriesPerTradingDay: int = Field(gt=0)
    timezone: str

    @model_validator(mode="after")
    def valid_timezone(self):
        try:
            ZoneInfo(self.timezone)
        except (KeyError, ValueError) as exc:
            raise ValueError("strategy entry count requires a valid IANA timezone") from exc
        return self

    def next_open_time(self, signal: Mapping[str, Any], created_at: Any) -> datetime:
        # Reuse the exact next-open lifecycle contract. A signal day is not a
        # fill day; missing clocks cannot be silently guessed across sessions.
        from .order_lifecycle import _exact_next_open_epoch
        epoch = _exact_next_open_epoch(signal, created_at)
        if epoch is None:
            raise ValueError("strategy entry count requires exact_next_open.v1 for next-open execution")
        return datetime.fromtimestamp(epoch, tz=UTC)


# Context/semantic registry for adapters: these are execution, never Risk rules.
STRATEGY_EXECUTION_SEMANTICS = {
    "strategy-next-open-schedule.v1": {
        "owner": "next_open_schedule.StrategyNextOpenSchedule",
        "input": "execution.strategyNextOpenSchedule",
        "clockBasis": "explicit_frozen_scheduled_closures",
        "missingReopenPolicy": "exact_next_open.v1_fail_closed",
    },
    "strategy-entry-count-limit.v1": {"owner": "filled_entry_budget.FilledEntryBudget",
        "countBasis": "applied_entry_order_first_fill", "scope": "source_strategy"},
    "strategy-entry-price-bounds.v1": {
        "priceBasis": "raw_next_open", "interval": "inclusive",
        "referenceOwner": "pending_order.signal.referenceLevels",
        "owner": "order_lifecycle.advance_pending_entry_order",
    },
    "strategy-session-close.v1": {
        "calendar": "execution.noOvernightSessionWindows",
        "owner": "historical_runtime.session_policy",
        "optionalLiquidationPricePolicy": "deadline_bar_open",
        "defaultLiquidationPricePolicy": "existing_causal_session_price",
    },
}
