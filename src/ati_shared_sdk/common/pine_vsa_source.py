"""Historical order reference for the published VSA Absorption defaults.

The frozen MNQ 5m chart input must start at its history origin and include all
relevant closed candles. This module is an offline comparison reference.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
from typing import Literal


TRADINGVIEW_SCRIPT_ID = "wPuAT5a1"
_BAR_DURATION = timedelta(minutes=5)
_TICK = 0.25
Side = Literal["long", "short"]
_ENTRY_IDS = {"long": "Absorb Long", "short": "Reject Short"}
_EXIT_IDS = {"long": "Exit Long", "short": "Exit Short"}


@dataclass(frozen=True, slots=True)
class _Bar:
    opened: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @classmethod
    def read(cls, row: Mapping) -> _Bar:
        opened = row.get("timestamp")
        if (
            not isinstance(opened, datetime)
            or opened.utcoffset() is None
            or opened.minute % 5
            or opened.second
            or opened.microsecond
            or row.get("symbol") != "MNQ"
            or row.get("timeframe") != "5m"
            or row.get("is_closed") is not True
            or row.get("end", opened + _BAR_DURATION) != opened + _BAR_DURATION
        ):
            raise ValueError("vsa_requires_closed_mnq_five_minute_bar")
        prices = [row.get(key) for key in ("open", "high", "low", "close")]
        if not all(type(value) in (int, float) and math.isfinite(value) and value > 0 for value in prices):
            raise ValueError("vsa_invalid_prices")
        opening, high, low, close = prices
        if low > min(opening, close) or high < max(opening, close):
            raise ValueError("vsa_invalid_prices")
        if not all(_on_tick(price) for price in prices):
            raise ValueError("vsa_bar_price_off_tick")
        volume = row.get("volume")
        if type(volume) not in (int, float) or not math.isfinite(volume) or volume < 0:
            raise ValueError("vsa_invalid_volume")
        return cls(opened.astimezone(UTC), opening, high, low, close, volume)


@dataclass(frozen=True, slots=True)
class VsaBracket:
    side: Side
    stop: float
    limit: float

    @property
    def entry_id(self) -> str:
        return _ENTRY_IDS[self.side]

    @property
    def order_id(self) -> str:
        return _EXIT_IDS[self.side]


@dataclass(frozen=True, slots=True)
class VsaDecision:
    evaluated_at: datetime
    entry_side: Side | None
    long_bracket: VsaBracket
    short_bracket: VsaBracket


@dataclass(frozen=True, slots=True)
class VsaFill:
    bar_open: datetime
    phase: Literal["open", "intrabar"]
    kind: Literal["entry", "exit"]
    side: Side
    order_id: str
    price: float
    reason: Literal["signal", "reversal", "stop", "target"]
    quantity: int
    commission: float


@dataclass(frozen=True, slots=True)
class VsaReplayStep:
    decision: VsaDecision
    fills: tuple[VsaFill, ...]
    position: Side | None
    next_bracket: VsaBracket | None
    pending_entry: Side | None


def _on_tick(price: float) -> bool:
    ticks = price / _TICK
    return abs(round(ticks) - ticks) <= 1e-9


def _crosses_level(price: float, level: float, *, rising: bool) -> bool:
    if _on_tick(level):
        tick_level = round(level / _TICK) * _TICK
        return price >= tick_level if rising else price <= tick_level
    floor, ceiling = math.floor(level / _TICK) * _TICK, math.ceil(level / _TICK) * _TICK
    if price == (floor if rising else ceiling):
        raise ValueError("vsa_unverified_bracket_tick_rounding")
    return price >= ceiling if rising else price <= floor


def _opening_touch(bar: _Bar, bracket: VsaBracket) -> Literal["stop", "target"] | None:
    if _crosses_level(bar.open, bracket.stop, rising=bracket.side == "short"):
        return "stop"
    if _crosses_level(bar.open, bracket.limit, rising=bracket.side == "long"):
        return "target"
    return None


def _intrabar_touch(
    bar: _Bar, bracket: VsaBracket,
) -> tuple[float, Literal["stop", "target"]] | None:
    long = bracket.side == "long"
    stop_extreme, target_extreme = (bar.low, bar.high) if long else (bar.high, bar.low)
    stop_hit = _crosses_level(stop_extreme, bracket.stop, rising=not long)
    target_hit = _crosses_level(target_extreme, bracket.limit, rising=long)
    if stop_hit and target_hit:
        high_distance, low_distance = bar.high - bar.open, bar.open - bar.low
        if high_distance == low_distance:
            raise ValueError("vsa_unverified_equal_distance_ohlc_path")
        target_hit = (high_distance < low_distance) == long
        stop_hit = not target_hit
    if not stop_hit and not target_hit:
        return None
    price = bracket.stop if stop_hit else bracket.limit
    if not _on_tick(price):
        raise ValueError("vsa_unverified_bracket_tick_rounding")
    return round(price / _TICK) * _TICK, "stop" if stop_hit else "target"


class PineVsaReferenceReplay:
    """Close decisions with next-open market orders and entry-ID-bound brackets."""

    def __init__(
        self,
        *,
        script_id: str,
        history_origin: datetime,
        commission_per_contract: float = 0.0,
        slippage_ticks: int = 0,
    ):
        if script_id != TRADINGVIEW_SCRIPT_ID:
            raise ValueError("vsa_reference_requires_published_script")
        if not isinstance(history_origin, datetime) or history_origin.utcoffset() is None:
            raise ValueError("vsa_reference_requires_history_origin")
        if (
            type(commission_per_contract) not in (float, int)
            or not math.isfinite(commission_per_contract)
            or commission_per_contract < 0
            or type(slippage_ticks) not in (int,)
            or slippage_ticks < 0
        ):
            raise ValueError("vsa_reference_invalid_costs")
        self._history_origin = history_origin.astimezone(UTC)
        self._commission = commission_per_contract
        self._slippage = slippage_ticks * _TICK
        self._volumes: deque[float] = deque(maxlen=20)
        self._deltas: deque[float] = deque(maxlen=5)
        self._previous_delta_side: Side | None = None
        self._previous_open: datetime | None = None
        self._position: Side | None = None
        self._previous_decision: VsaDecision | None = None

    def step(self, row: Mapping) -> VsaReplayStep:
        bar = _Bar.read(row)
        if self._previous_open is None and bar.opened != self._history_origin:
            raise ValueError("vsa_reference_history_origin_mismatch")
        if self._previous_open is not None and bar.opened <= self._previous_open:
            raise ValueError("vsa_reference_bars_out_of_order")

        fills, position = self._match(bar)
        decision = self._evaluate(bar)
        pending = decision.entry_side if decision.entry_side != position else None
        self._previous_open, self._position, self._previous_decision = bar.opened, position, decision
        next_bracket = self._bracket(decision, position) if position else None
        return VsaReplayStep(decision, tuple(fills), position, next_bracket, pending)

    def _evaluate(self, bar: _Bar) -> VsaDecision:
        self._volumes.append(bar.volume)
        high_volume = len(self._volumes) == 20 and bar.volume > (math.fsum(self._volumes) / 20) * 1.7
        delta_side: Side | None = None
        if bar.high > bar.low:
            delta = bar.volume * (bar.close - bar.open) / (bar.high - bar.low)
            self._deltas.append(delta)
            if len(self._deltas) == 5:
                average = math.fsum(self._deltas) / 5
                if delta > average:
                    delta_side = "long"
                elif delta < average:
                    delta_side = "short"
        entry: Side | None = None
        if high_volume and delta_side == "long" and self._previous_delta_side == "short" and bar.close > bar.open:
            entry = "long"
        elif high_volume and delta_side == "short" and self._previous_delta_side == "long" and bar.close < bar.open:
            entry = "short"
        self._previous_delta_side = delta_side
        return VsaDecision(
            bar.opened + _BAR_DURATION,
            entry,
            VsaBracket("long", bar.low * 0.99, bar.close * 1.035),
            VsaBracket("short", bar.high * 1.01, bar.close * 0.965),
        )

    @staticmethod
    def _bracket(decision: VsaDecision, side: Side) -> VsaBracket:
        return decision.long_bracket if side == "long" else decision.short_bracket

    def _match(self, bar: _Bar) -> tuple[list[VsaFill], Side | None]:
        previous = self._previous_decision
        position = self._position
        fills: list[VsaFill] = []
        if previous is None:
            return fills, position
        bracket = self._bracket(previous, position) if position else None
        pending = previous.entry_side if previous.entry_side != position else None
        opening_touch = _opening_touch(bar, bracket) if bracket is not None else None
        if pending is not None:
            if opening_touch is not None:
                raise ValueError("vsa_unverified_reversal_and_bracket_at_open")
            bracket = self._bracket(previous, pending)
            if _opening_touch(bar, bracket) is not None:
                raise ValueError("vsa_unverified_new_entry_and_bracket_at_open")
            entry_order = _ENTRY_IDS[pending]
            if position is not None:
                fills.append(self._fill(bar, "open", "exit", position, entry_order, bar.open, "reversal"))
            fills.append(self._fill(bar, "open", "entry", pending, entry_order, bar.open, "signal"))
            position = pending
        elif opening_touch is not None and bracket is not None:
            fills.append(self._fill(bar, "open", "exit", bracket.side, bracket.order_id, bar.open, opening_touch))
            return fills, None

        if bracket is not None:
            hit = _intrabar_touch(bar, bracket)
            if hit is not None:
                price, reason = hit
                fills.append(self._fill(bar, "intrabar", "exit", bracket.side, bracket.order_id, price, reason))
                position = None
        return fills, position

    def _fill(
        self,
        bar: _Bar,
        phase: Literal["open", "intrabar"],
        kind: Literal["entry", "exit"],
        side: Side,
        order_id: str,
        price: float,
        reason: Literal["signal", "reversal", "stop", "target"],
    ) -> VsaFill:
        if reason != "target":
            is_buy = (side == "long") == (kind == "entry")
            price += self._slippage if is_buy else -self._slippage
        if price <= 0:
            raise ValueError("vsa_reference_invalid_fill_price")
        return VsaFill(bar.opened, phase, kind, side, order_id, price, reason, 1, self._commission)
