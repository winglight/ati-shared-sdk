"""Local Screener rule contract and causal incremental pattern state.

The same state consumes completed bars in a live instance and a historical
portfolio. It emits an entry proposal, never an order or trading authority.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
import math
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from .screener_trading import ScreenerRiskPolicy, instant

SCREENER_STRATEGY_VERSION = "ati-screener-strategy.v1"
PATTERN_SEMANTICS = "screener-patterns.v1-wilder14-rth-hlc3-next-open"


class ScreenerRiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)
    per_trade_loss: Decimal = Field(alias="perTradeLoss", gt=0)
    max_notional: Decimal = Field(alias="maxNotional", gt=0)
    max_positions: int = Field(alias="maxPositions", strict=True, ge=1)
    daily_entries: int = Field(alias="dailyEntries", strict=True, ge=1)
    cooldown_seconds: int = Field(alias="cooldownSeconds", strict=True, ge=0)
    loss_count_stop: int = Field(alias="lossCountStop", strict=True, ge=1)
    account_daily_loss: Decimal = Field(alias="accountDailyLoss", gt=0)
    max_stop_atr: Decimal = Field(alias="maxStopAtr", gt=0)
    max_chase_atr: Decimal = Field(alias="maxChaseAtr", gt=0)

    def policy(self):
        return ScreenerRiskPolicy(**self.model_dump())


class ScreenerPatternConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)
    entry_start: str = Field(alias="entryStart", pattern=r"^\d{2}:\d{2}$")
    entry_end: str = Field(alias="entryEnd", pattern=r"^\d{2}:\d{2}$")
    stop_atr_buffer: Decimal = Field(alias="stopAtrBuffer", ge=0)
    target_r: Decimal = Field(alias="targetR", gt=0)
    rise_atr: Decimal | None = Field(default=None, alias="riseAtr", gt=0)
    consolidation_atr: Decimal | None = Field(default=None, alias="consolidationAtr", gt=0)
    breakout_volume_multiple: Decimal | None = Field(default=None, alias="breakoutVolumeMultiple", gt=0)
    flatten_minutes_before_close: Literal[5] = Field(alias="flattenMinutesBeforeClose")

    @model_validator(mode="after")
    def valid_times(self):
        from datetime import time
        start, end = time.fromisoformat(self.entry_start), time.fromisoformat(self.entry_end)
        if not start < end:
            raise ValueError("SCREENER_ENTRY_WINDOW_INVALID")
        return self


class ScreenerStrategyContract(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)
    schema_version: Literal[SCREENER_STRATEGY_VERSION] = Field(alias="schemaVersion")
    workflow_id: str = Field(alias="workflowId", min_length=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    usage: Literal["SCREENER"]
    pattern: Literal["ORB15", "VWAP_FIRST_PULLBACK", "CONSOLIDATION_BREAKOUT"]
    timeframe: Literal["5m"]
    timezone: Literal["America/New_York"]
    semantics: Literal[PATTERN_SEMANTICS]
    parameters: ScreenerPatternConfig
    risk: ScreenerRiskConfig

    @model_validator(mode="after")
    def complete_pattern(self):
        if self.pattern == "CONSOLIDATION_BREAKOUT" and any(value is None for value in (
            self.parameters.rise_atr, self.parameters.consolidation_atr,
            self.parameters.breakout_volume_multiple,
        )):
            raise ValueError("SCREENER_CONSOLIDATION_PARAMETERS_REQUIRED")
        self.risk.policy()
        return self


@dataclass
class ScreenerPatternState:
    contract: ScreenerStrategyContract
    selected_at: datetime
    session_open: datetime
    session_close: datetime
    history: list[dict] = field(default_factory=list)
    true_ranges: list[float] = field(default_factory=list)
    atr: float | None = None
    previous_close: float | None = None
    vwap_notional: float = 0
    vwap_volume: float = 0
    opening_high: float | None = None
    opening_bars: int = 0
    pullback: dict | None = None
    first_touch_used: bool = False
    formation: dict | None = None
    next_formation_index: int = 5
    proposal_emitted: bool = False
    last_end: datetime | None = None

    def __post_init__(self):
        self.selected_at, self.session_open, self.session_close = map(instant,
            (self.selected_at, self.session_open, self.session_close))
        if not self.session_open <= self.selected_at < self.session_close:
            raise ValueError("SCREENER_SELECTION_OUTSIDE_SESSION")

    def in_entry_window(self, at):
        local = instant(at).astimezone(ZoneInfo(self.contract.timezone)).strftime("%H:%M")
        return self.contract.parameters.entry_start <= local < self.contract.parameters.entry_end

    def on_closed_bar(self, bar: dict) -> dict | None:
        """A proposal is valid only for the immediately following bar open.

        ATR uses 14 true ranges, seeded by their arithmetic mean then Wilder's
        recurrence. VWAP resets at RTH open and uses HLC3 times actual volume.
        Formation bars may precede selection; qualifying confirmation bars must
        start at or after selectedAt. Entry windows are [start, end).
        """
        start = instant(bar["start"] if "start" in bar else bar["timestamp"])
        end = instant(bar.get("end", start + timedelta(minutes=5)))
        if end - start != timedelta(minutes=5) or bar.get("is_closed", True) is not True:
            raise ValueError("SCREENER_COMPLETE_FIVE_MINUTE_BAR_REQUIRED")
        if self.last_end is not None and start < self.last_end:
            raise ValueError("SCREENER_BAR_ORDER_INVALID")
        try:
            opening, high, low, close, volume = (float(bar[key]) for key in ("open", "high", "low", "close", "volume"))
            if (any(isinstance(bar[key], bool) for key in ("open", "high", "low", "close", "volume"))
                    or not all(math.isfinite(value) for value in (opening, high, low, close, volume))
                    or low <= 0 or volume < 0 or high < max(opening, low, close) or low > min(opening, close)):
                raise ValueError("SCREENER_BAR_VALUES_INVALID")
        except (TypeError, KeyError, OverflowError) as exc:
            raise ValueError("SCREENER_BAR_VALUES_INVALID") from exc
        self.last_end = end
        tr = high - low if self.previous_close is None else max(high-low, abs(high-self.previous_close), abs(low-self.previous_close))
        self.previous_close = close
        if self.atr is None:
            self.true_ranges.append(tr)
            if len(self.true_ranges) == 14:
                self.atr = sum(self.true_ranges) / 14
        else:
            self.atr = (self.atr * 13 + tr) / 14
        if start < self.session_open or end > self.session_close:
            return None
        self.vwap_volume += volume
        self.vwap_notional += (high+low+close)/3 * volume
        vwap = self.vwap_notional / self.vwap_volume if self.vwap_volume > 0 else None
        row = {**bar, "start": start.isoformat(), "end": end.isoformat(), "vwap": vwap, "atr": self.atr}
        previous = self.history[-1] if self.history else None
        if end <= self.session_open + timedelta(minutes=15):
            self.opening_high = max(self.opening_high or high, high)
            self.opening_bars += 1
        index = len(self.history)
        self.history.append(row)
        if not self.atr or not vwap or self.proposal_emitted:
            return None
        eligible = start >= self.selected_at and self.in_entry_window(end)
        params = self.contract.parameters
        stop, failure, ceiling = None, None, None
        if self.contract.pattern == "ORB15":
            if eligible and self.opening_bars == 3 and previous and close > self.opening_high and close > vwap:
                stop, failure = float(previous["low"]), self.opening_high
        elif self.contract.pattern == "VWAP_FIRST_PULLBACK":
            if self.pullback is not None:
                self.pullback["low"] = min(self.pullback["low"], low)
                age = index - self.pullback["index"]
                if eligible and 1 <= age <= 2 and previous and close > vwap and close > float(previous["high"]):
                    stop, failure, ceiling = self.pullback["low"], vwap, self.pullback["priorHigh"]
                if age >= 2:
                    self.pullback = None
            elif not self.first_touch_used and start >= self.selected_at and previous and low <= vwap <= high:
                recent = self.history[-4:-1]
                rising = len(self.history) >= 3 and self.history[-3]["vwap"] is not None and vwap > self.history[-3]["vwap"]
                if len(recent) == 3 and rising and all(item["vwap"] is not None and float(item["close"]) > item["vwap"] for item in recent):
                    self.first_touch_used = True
                    self.pullback = {"index": index, "low": low, "priorHigh": max(float(item["high"]) for item in self.history[:-1])}
        else:
            if self.formation is not None:
                age = index - self.formation["index"]
                if eligible and 1 <= age <= 2 and close > self.formation["breakout"] and volume >= self.formation["averageVolume"] * float(params.breakout_volume_multiple):
                    stop, failure = self.formation["low"], self.formation["breakout"]
                if age >= 2:
                    self.formation = None
            # Freeze the first valid six-bar formation; never redraw an active range.
            if self.formation is None and stop is None and index >= self.next_formation_index:
                rise, base = self.history[-6:-3], self.history[-3:]
                base_high, base_low = max(float(x["high"]) for x in base), min(float(x["low"]) for x in base)
                if (float(rise[-1]["close"]) - float(rise[0]["open"]) >= float(params.rise_atr) * self.atr
                    and base_high - base_low <= float(params.consolidation_atr) * self.atr
                    and all(x["vwap"] is not None and float(x["close"]) > x["vwap"] for x in base)):
                    self.formation = {"index": index, "low": base_low,
                        "breakout": max(base_high, max(float(x["high"]) for x in rise)),
                        "averageVolume": sum(float(x["volume"]) for x in base)/3}
                    self.next_formation_index = index + 6
        if stop is None:
            return None
        self.proposal_emitted = True
        return {"confirmationAt": end.isoformat(), "executeAt": end.isoformat(),
            "confirmationClose": close, "atr": self.atr,
            "stopPrice": stop - float(params.stop_atr_buffer)*self.atr,
            "failureLevel": failure, "priorHigh": ceiling,
            "pattern": self.contract.pattern, "semantics": PATTERN_SEMANTICS}

    def failure_exit(self, bar):
        if self.contract.pattern == "VWAP_FIRST_PULLBACK":
            return bool(self.history and self.history[-1]["vwap"] is not None and float(bar["close"]) < self.history[-1]["vwap"])
        return False

    def snapshot(self):
        from dataclasses import fields
        result = {item.name: getattr(self, item.name) for item in fields(self)}
        result["contract"] = self.contract.model_dump(mode="json", by_alias=True)
        for name in ("selected_at", "session_open", "session_close", "last_end"):
            result[name] = result[name].isoformat() if result[name] else None
        return {"schemaVersion": PATTERN_SEMANTICS, **result}

    @classmethod
    def restore(cls, snapshot):
        value = dict(snapshot)
        if value.pop("schemaVersion", None) != PATTERN_SEMANTICS:
            raise ValueError("SCREENER_PATTERN_STATE_VERSION_MISMATCH")
        value["contract"] = ScreenerStrategyContract.model_validate(value["contract"])
        if value.get("last_end"):
            value["last_end"] = instant(value["last_end"])
        return cls(**value)
