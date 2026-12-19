"""Order decisions for the frozen NQ ORB/VWAP Pine v5 source (BUG-1099).

This is a historical close-evaluation reference. The execution owner supplies
the exchange trading-day identity and the position actually observed after
standing orders have matched. Submitted orders, especially exits for a new
opposite entry, are not receipts from the TradingView broker emulator.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import zip_longest
import math
from typing import Literal
from zoneinfo import ZoneInfo

from .source_execution_contract import PineAtrState


SOURCE_CODE_HASH = "3eca83f9ba5cbbbc2ae2430b4ecf335c332a96e8d1e5cfbdb65a7340b2196ad0"
_NEW_YORK = ZoneInfo("America/New_York")
_MINUTE = timedelta(minutes=1)
_TICK = 0.25
Side = Literal["long", "short"]


@dataclass(frozen=True, slots=True)
class Position:
    side: Side
    average_price: float


@dataclass(frozen=True, slots=True)
class MarketEntry:
    order_id: Literal["L", "S"]
    side: Side
    quantity: int


@dataclass(frozen=True, slots=True)
class BracketOrder:
    order_id: Literal["L-Exit", "S-Exit"]
    from_entry: Literal["L", "S"]
    stop: float | None
    limit: float | None


@dataclass(frozen=True, slots=True)
class MarketExit:
    from_entry: Literal["L", "S"] | None
    reason: Literal["Time Exit", "Session End"]


@dataclass(frozen=True, slots=True)
class CloseDecision:
    bar_open: datetime
    evaluated_at: datetime
    entry: MarketEntry | None
    brackets: tuple[BracketOrder, BracketOrder]
    market_exits: tuple[MarketExit, ...]
    position_before_close_orders: Position | None
    bars_in_position: int
    submitted_entries_today: int
    atr: float | None
    vwap: float | None


@dataclass(frozen=True, slots=True)
class Fill:
    kind: Literal["entry", "exit"]
    side: Side
    order_id: str
    price: float
    timestamp: datetime
    reason: str


@dataclass(frozen=True, slots=True)
class ReplayStep:
    decision: CloseDecision
    fills: tuple[Fill, ...]
    position: Position | None
    standing_bracket: BracketOrder | None


@dataclass(frozen=True, slots=True)
class TraceScope:
    source_code_hash: str
    instrument: Literal["NQ", "MNQ"]
    chart_symbol: str
    timeframe: Literal["1m"]
    history_origin: datetime
    last_bar_open: datetime


@dataclass(frozen=True, slots=True)
class TraceFill:
    # Strategy reports can label fills with the candle's timestamp. Compare
    # that label directly, including for orders processed at the candle close.
    bar_open: datetime
    kind: Literal["entry", "exit"]
    side: Side
    order_id: str
    price: float
    quantity: int


def _positive_price(value: object) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value > 0
    except OverflowError:
        return False


def _closed_open(bar: Mapping, instrument: str) -> datetime:
    opened = bar.get("timestamp")
    if (
        not isinstance(opened, datetime)
        or opened.utcoffset() is None
        or opened.second
        or opened.microsecond
        or bar.get("timeframe") != "1m"
        or bar.get("symbol") != instrument
        or bar.get("is_closed") is not True
        or bar.get("end", opened + _MINUTE) != opened + _MINUTE
    ):
        raise ValueError("orb_source_requires_closed_one_minute_bars")
    return opened.astimezone(UTC)


class PineOrbSource:
    """State for the exact published defaults on standard one-minute candles."""

    def __init__(
        self, *, source_code_hash: str, history_origin: datetime, instrument: Literal["NQ", "MNQ"]
    ):
        if source_code_hash != SOURCE_CODE_HASH:
            raise ValueError("orb_source_code_hash_mismatch")
        if not isinstance(history_origin, datetime) or history_origin.utcoffset() is None:
            raise ValueError("orb_source_history_origin_required")
        if instrument not in {"NQ", "MNQ"}:
            raise ValueError("orb_source_requires_pinned_nq_or_mnq_instrument")
        self.instrument = instrument
        self._origin = history_origin.astimezone(UTC)
        self._previous: datetime | None = None
        self._trading_day: date | None = None
        self._atr = PineAtrState(
            length=14, identity=f"{SOURCE_CODE_HASH}:{instrument}:{self._origin.isoformat()}"
        )
        self._volume = deque(maxlen=20)
        self._session_volume = 0.0
        self._session_price_volume = 0.0
        self._opening_high: float | None = None
        self._opening_low: float | None = None
        self._entry_bar: int | None = None
        self._bars = 0
        self._submitted = 0

    def close(self, bar: Mapping, *, trading_day: date, position: Position | None) -> CloseDecision:
        opened = _closed_open(bar, self.instrument)
        if (self._previous is None and opened != self._origin) or (
            self._previous is not None and opened <= self._previous
        ):
            raise ValueError("orb_source_history_origin_or_order_mismatch")
        if type(trading_day) is not date or (
            self._trading_day is not None and trading_day < self._trading_day
        ):
            raise ValueError("orb_source_requires_exchange_trading_day")
        prices = [bar.get(key) for key in ("open", "high", "low", "close")]
        if not all(_positive_price(value) for value in prices):
            raise ValueError("orb_source_invalid_prices")
        opening, high, low, close = prices
        if low > min(opening, close) or high < max(opening, close):
            raise ValueError("orb_source_invalid_prices")
        volume = bar.get("volume")
        if type(volume) not in (int, float) or (volume != 0 and not _positive_price(volume)):
            raise ValueError("orb_source_requires_observed_volume")
        if position is not None and (
            position.side not in {"long", "short"} or not _positive_price(position.average_price)
        ):
            raise ValueError("orb_source_invalid_observed_position")

        local = opened.astimezone(_NEW_YORK)
        minute = local.hour * 60 + local.minute
        new_day = trading_day != self._trading_day
        session_volume = (0.0 if new_day else self._session_volume) + volume
        price_volume = (0.0 if new_day else self._session_price_volume) + (
            (high + low + close) / 3.0
        ) * volume
        if not math.isfinite(price_volume) or not math.isfinite(session_volume):
            raise ValueError("orb_source_invalid_vwap_state")
        atr = self._atr.update(opened, high, low, close)
        self._previous, self._trading_day = opened, trading_day
        self._session_volume, self._session_price_volume = session_volume, price_volume
        self._volume.append(volume)
        vwap = price_volume / session_volume if session_volume else None
        volume_passes = len(self._volume) == 20 and volume > math.fsum(self._volume) / 20.0
        if new_day:
            self._submitted = 0
        if new_day or minute == 570:
            self._opening_high = self._opening_low = None
        inside_opening_range = 570 <= minute < 585
        if inside_opening_range:
            self._opening_high = (
                high if self._opening_high is None else max(self._opening_high, high)
            )
            self._opening_low = low if self._opening_low is None else min(self._opening_low, low)

        in_trade_session = 570 <= minute < 900
        entry = None
        if (
            in_trade_session
            and not inside_opening_range
            and self._opening_high is not None
            and self._submitted < 4
            and volume_passes
            and vwap is not None
        ):
            if close > max(self._opening_high, vwap) and (
                position is None or position.side == "short"
            ):
                entry = MarketEntry("L", "long", 1)
            elif close < min(self._opening_low, vwap) and (
                position is None or position.side == "long"
            ):
                entry = MarketEntry("S", "short", 1)
            if entry is not None:
                self._submitted += 1

        # Pine submits both named exits against the pre-fill average. Do not
        # reprice the pending opposite entry at its eventual execution price.
        average = position.average_price if position is not None and atr is not None else None
        if average is None:
            brackets = (
                BracketOrder("L-Exit", "L", None, None),
                BracketOrder("S-Exit", "S", None, None),
            )
        else:
            brackets = (
                BracketOrder("L-Exit", "L", average - atr, average + 1.4 * atr),
                BracketOrder("S-Exit", "S", average + atr, average - 1.4 * atr),
            )

        exits = []
        if position is None:
            self._entry_bar = None
            bars_held = 0
        else:
            if self._entry_bar is None:
                self._entry_bar = self._bars
            bars_held = self._bars - self._entry_bar
            if bars_held >= 30:
                exits.append(MarketExit("L" if position.side == "long" else "S", "Time Exit"))
            if not in_trade_session:
                exits.append(MarketExit(None, "Session End"))
        self._bars += 1
        return CloseDecision(
            opened,
            opened + _MINUTE,
            entry,
            brackets,
            tuple(exits),
            position,
            bars_held,
            self._submitted,
            atr,
            vwap,
        )


def _touch(price: float, bracket: BracketOrder) -> str | None:
    direction = 1 if bracket.from_entry == "L" else -1
    if bracket.stop is not None and (price - bracket.stop) * direction <= 0:
        return "stop"
    if bracket.limit is not None and (price - bracket.limit) * direction >= 0:
        return "target"
    return None


def _close_touch(price: float, bracket: BracketOrder) -> str | None:
    if any(
        value is not None and abs(price - value) < _TICK and _fractional_tick(value)
        for value in (bracket.stop, bracket.limit)
    ):
        raise ValueError("orb_source_fractional_tick_execution_unproven")
    return _touch(price, bracket)


def _standing_fill(bar: Mapping, bracket: BracketOrder, position: Position) -> Fill | None:
    opened, high, low = bar["open"], bar["high"], bar["low"]
    timestamp = bar["timestamp"]
    stop, target = bracket.stop, bracket.limit
    gap = _touch(opened, bracket)
    if gap:
        level = stop if gap == "stop" else target
        if abs(opened - level) < _TICK and _fractional_tick(level):
            raise ValueError("orb_source_fractional_tick_execution_unproven")
        return Fill("exit", position.side, bracket.order_id, opened, timestamp, gap)
    long = position.side == "long"
    stop_hit = stop is not None and (low <= stop if long else high >= stop)
    target_hit = target is not None and (high >= target if long else low <= target)
    # OHLC cannot establish the broker's tick rounding around a fractional
    # theoretical trigger. Don't infer the fill or absence of a fill there.
    for value, hit, extreme in (
        (stop, stop_hit, low if long else high),
        (target, target_hit, high if long else low),
    ):
        if value is not None and _fractional_tick(value) and (hit or abs(extreme - value) < _TICK):
            raise ValueError("orb_source_fractional_tick_execution_unproven")
    if not (stop_hit or target_hit):
        return None
    if stop_hit and target_hit:
        rise, drop = high - opened, opened - low
        if rise == drop:
            raise ValueError("orb_source_equal_distance_dual_touch_unproven")
        target_hit = (rise < drop) == long
    return Fill(
        "exit",
        position.side,
        bracket.order_id,
        target if target_hit else stop,
        timestamp + _MINUTE,
        "target" if target_hit else "stop",
    )


def _fractional_tick(value: float) -> bool:
    return not math.isclose(value / _TICK, round(value / _TICK), rel_tol=0, abs_tol=1e-8)


class PineOrbReferenceReplay:
    """Local replay for source comparison, with unresolved broker paths rejected.

    Input bars must share the publication's chart settings and trading days.
    It deliberately has no fallback from ambiguous executions to a different
    fill rule, and is not an Original Audit execution admission contract.
    """

    def __init__(
        self, *, source_code_hash: str, history_origin: datetime, instrument: Literal["NQ", "MNQ"]
    ):
        self._source = PineOrbSource(
            source_code_hash=source_code_hash, history_origin=history_origin, instrument=instrument
        )
        self._position: Position | None = None
        self._bracket: BracketOrder | None = None
        self._failed = False

    def step(self, bar: Mapping, *, trading_day: date) -> ReplayStep:
        if self._failed:
            raise ValueError("orb_source_replay_requires_fresh_history_after_failure")
        working_position, standing = self._position, self._bracket
        fills: list[Fill] = []
        try:
            _closed_open(bar, self._source.instrument)
            if working_position is not None and standing is not None:
                if any(
                    not _positive_price(bar.get(key)) for key in ("open", "high", "low", "close")
                ):
                    raise ValueError("orb_source_invalid_prices")
                prior_fill = _standing_fill(bar, standing, working_position)
                if prior_fill is not None:
                    fills.append(prior_fill)
                    working_position = None
            decision = self._source.close(bar, trading_day=trading_day, position=working_position)
            close = bar["close"]
            effective = decision.evaluated_at
            old_bracket = (
                decision.brackets[working_position.side == "short"]
                if working_position is not None
                else None
            )
            close_touch = _close_touch(close, old_bracket) if old_bracket is not None else None
            standing = None
            if decision.entry is not None:
                entry = decision.entry
                proposed = decision.brackets[entry.side == "short"]
                if decision.market_exits or close_touch or _close_touch(close, proposed):
                    raise ValueError("orb_source_competing_close_orders_need_native_trace")
                if working_position is not None:
                    fills.append(
                        Fill(
                            "exit",
                            working_position.side,
                            entry.order_id,
                            close,
                            effective,
                            "reversal",
                        )
                    )
                fills.append(Fill("entry", entry.side, entry.order_id, close, effective, "entry"))
                working_position = Position(entry.side, close)
                standing = proposed if proposed.stop is not None else None
            elif working_position is not None:
                if len(decision.market_exits) > 1 or (decision.market_exits and close_touch):
                    raise ValueError("orb_source_competing_close_orders_need_native_trace")
                if decision.market_exits:
                    order = decision.market_exits[0]
                    fills.append(
                        Fill(
                            "exit",
                            working_position.side,
                            order.from_entry or "Close all",
                            close,
                            effective,
                            order.reason,
                        )
                    )
                    working_position = None
                elif close_touch:
                    fills.append(
                        Fill(
                            "exit",
                            working_position.side,
                            old_bracket.order_id,
                            close,
                            effective,
                            close_touch,
                        )
                    )
                    working_position = None
                elif old_bracket.stop is not None:
                    standing = old_bracket
        except ValueError:
            self._failed = True
            raise
        self._position, self._bracket = working_position, standing
        return ReplayStep(decision, tuple(fills), working_position, standing)


def compare_native_trace(
    bars: Iterable[tuple[Mapping, date]],
    *,
    bar_scope: TraceScope,
    native_scope: TraceScope,
    native_fills: Iterable[TraceFill],
) -> int:
    """Check ordered one-contract fill legs against a separately exported report.

    Both scopes use the observed chart symbol and complete history, including
    an explicit last candle. Normalize the report into candle-open labels and
    preserve order within each candle. An exit leg's side is the position it
    closes. A two-contract reversal has one exit leg and one entry leg.
    """
    if bar_scope != native_scope:
        raise ValueError("orb_source_native_trace_scope_mismatch")
    if not bar_scope.chart_symbol.strip() or bar_scope.timeframe != "1m":
        raise ValueError("orb_source_native_trace_invalid_scope")
    start, end = bar_scope.history_origin, bar_scope.last_bar_open
    if (
        any(
            value.utcoffset() is None or value.second or value.microsecond for value in (start, end)
        )
        or start > end
    ):
        raise ValueError("orb_source_native_trace_invalid_window")

    replay = PineOrbReferenceReplay(
        source_code_hash=bar_scope.source_code_hash,
        history_origin=start,
        instrument=bar_scope.instrument,
    )

    def replayed_fills() -> Iterable[TraceFill]:
        last = None
        for bar, trading_day in bars:
            opened = _closed_open(bar, bar_scope.instrument)
            if opened > end:
                raise ValueError("orb_source_native_trace_candles_outside_window")
            try:
                step = replay.step(bar, trading_day=trading_day)
            except ValueError as error:
                raise ValueError(f"{error} at candle {opened.isoformat()}") from error
            last = opened
            for fill in step.fills:
                yield TraceFill(opened, fill.kind, fill.side, fill.order_id, fill.price, 1)
        if last != end:
            raise ValueError("orb_source_native_trace_candles_incomplete")

    matched = 0
    for modeled, native in zip_longest(replayed_fills(), native_fills):
        if modeled is None or native is None or modeled != native:
            raise ValueError(
                f"orb_source_native_fill_mismatch at leg {matched + 1}: "
                f"modeled={modeled!r}, native={native!r}"
            )
        matched += 1
    return matched
