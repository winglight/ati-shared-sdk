"""Canonical pending entry order lifecycle shared by historical and live runtimes."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .workflow_timeframes import workflow_timeframe_seconds
from .strategy_execution import StrategyEntryPriceBounds
from .next_open_schedule import StrategyNextOpenPolicy
from .next_open_diagnostics import NextOpenExecutionError


OrderLifecycleState = Literal[
    "ENTRY_CANDIDATE", "RISK_ALLOWED", "PENDING_ORDER", "FILLED", "CANCELLED",
    "EXPIRED", "REJECTED", "PARTIALLY_FILLED", "POSITION_OPEN", "POSITION_CLOSED",
]


class PendingEntryOrder(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    order_id: str = Field(alias="orderId")
    state: OrderLifecycleState = "PENDING_ORDER"
    symbol: str
    side: Literal["BUY", "SELL"]
    order_type: Literal["MKT", "LMT"] = Field(alias="orderType")
    quantity: float = Field(gt=0)
    limit_price: float | None = Field(default=None, alias="limitPrice")
    created_at: str = Field(alias="createdAt")
    created_bar_index: int = Field(alias="createdBarIndex")
    max_age_bars: int | None = Field(default=None, alias="maxAgeBars")
    max_age_seconds: int | None = Field(default=None, alias="maxAgeSeconds")
    signal: dict[str, Any] = Field(default_factory=dict)
    last_evaluated_timestamp: str | None = Field(default=None, alias="lastEvaluatedTimestamp")


class OrderLifecycleEvent(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: str
    state: OrderLifecycleState
    order_id: str = Field(alias="orderId")
    timestamp: str
    price: float | None = None
    reason: str
    trace: dict[str, Any] = Field(default_factory=dict)


class PendingExitOrder(BaseModel):
    """A reduce-only exit whose ownership remains attached until its fills flatten the position."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    order_id: str = Field(alias="orderId")
    state: OrderLifecycleState = "PENDING_ORDER"
    symbol: str
    side: Literal["BUY", "SELL"]
    order_type: Literal["MKT", "LMT"] = Field(alias="orderType")
    quantity: float = Field(gt=0)
    filled_quantity: float = Field(default=0.0, ge=0, alias="filledQuantity")
    limit_price: float | None = Field(default=None, alias="limitPrice")
    created_at: str = Field(alias="createdAt")
    created_bar_index: int = Field(alias="createdBarIndex")
    max_age_bars: int | None = Field(default=None, alias="maxAgeBars")
    max_age_seconds: int | None = Field(default=None, alias="maxAgeSeconds")
    owner_route_key: str | None = Field(default=None, alias="ownerRouteKey")
    entry_route_episode_id: str | None = Field(default=None, alias="entryRouteEpisodeId")
    signal: dict[str, Any] = Field(default_factory=dict)
    last_evaluated_timestamp: str | None = Field(default=None, alias="lastEvaluatedTimestamp")

    @property
    def remaining_quantity(self) -> float:
        return max(self.quantity - self.filled_quantity, 0.0)


def _next_open_clock(signal: Mapping[str, Any], created_at: Any) -> tuple[str | None, float | None]:
    metadata = signal.get('metadata')
    if not isinstance(metadata, Mapping) or metadata.get('nextBarOpenContract') is None:
        return None, None
    if metadata['nextBarOpenContract'] not in {'exact_next_open.v1', 'next_observed_open.v1'}:
        raise ValueError('exact_next_bar_open_contract_invalid')
    expected = metadata.get('expectedNextBarOpenEpoch')
    if (type(expected) not in (int, float) or not math.isfinite(expected)
            or expected < datetime.fromisoformat(_timestamp(created_at).replace('Z','+00:00')).timestamp()):
        raise ValueError('exact_next_bar_open_clock_invalid')
    return metadata['nextBarOpenContract'], float(expected)


def _exact_next_open_epoch(signal: Mapping[str, Any], created_at: Any) -> float | None:
    mode, epoch = _next_open_clock(signal, created_at)
    return epoch if mode == 'exact_next_open.v1' else None


def assert_terminal_exit_open_available(pending) -> None:
    """A report boundary cannot replace an unresolved contracted exit quote."""
    if pending is None or pending.state not in {'PENDING_ORDER', 'PARTIALLY_FILLED'}:
        return
    mode, expected = _next_open_clock(pending.signal, pending.created_at)
    if mode == 'exact_next_open.v1':
        raise NextOpenExecutionError('exact_next_bar_open_exit_unavailable',
            symbol=pending.symbol, expectedOpenEpoch=expected,
            signalCreatedAt=pending.created_at, orderId=pending.order_id)


def _observed_open_price(bar):
    value = bar.get('open')
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('observed_next_open_requires_finite_open')
    return float(value)


def create_pending_entry_order(
    signal: Mapping[str, Any],
    *,
    order_spec: Mapping[str, Any],
    bar_index: int,
    timestamp: Any,
    entry_price_bounds: StrategyEntryPriceBounds | None = None,
    next_open_schedule: StrategyNextOpenPolicy | None = None,
) -> tuple[PendingEntryOrder, OrderLifecycleEvent]:
    if next_open_schedule is not None:
        signal = next_open_schedule.bind(signal, created_at=timestamp, symbol=str(signal.get("symbol") or ""))
    defaults = order_spec.get("defaults") if isinstance(order_spec.get("defaults"), Mapping) else order_spec
    order_type = str(signal.get("orderType") or defaults.get("orderType") or "LMT").upper()
    order_type = "LMT" if order_type in {"LIMIT", "LMT"} else "MKT"
    side = "BUY" if str(signal.get("action") or signal.get("side") or "").upper() in {"BUY", "LONG"} else "SELL"
    limit = _number(signal.get("entryPrice") or signal.get("limitPrice") or signal.get("price"))
    if order_type == "LMT" and limit is None:
        raise ValueError("Limit entry orders require signal.entryPrice or signal.limitPrice.")
    if entry_price_bounds is not None:
        if order_type != "MKT":
            raise ValueError("strategy entry price bounds require a market next-open order")
        entry_price_bounds.resolve(signal)
        signal = copy.deepcopy(dict(signal))
    created_at = _timestamp(timestamp)
    mode, _ = _next_open_clock(signal, created_at)
    if mode == 'next_observed_open.v1' and order_type != 'MKT':
        raise ValueError('observed_next_open_requires_market_order')
    pending = PendingEntryOrder(
        orderId=_stable_order_id("entry", signal, bar_index, created_at),
        symbol=str(signal.get("symbol") or "").strip().upper(), side=side, orderType=order_type,
        quantity=abs(_number(signal.get("effectiveQuantity") or signal.get("quantity") or defaults.get("defaultQuantity")) or 1.0),
        limitPrice=limit if order_type == "LMT" else None, createdAt=created_at, createdBarIndex=bar_index,
        maxAgeBars=_int(signal.get("maxAgeBars") or defaults.get("maxAgeBars")),
        maxAgeSeconds=_int(signal.get("maxAgeSeconds") or defaults.get("maxAgeSeconds")), signal=dict(signal),
    )
    return pending, OrderLifecycleEvent(type="order.pending.created", state="PENDING_ORDER", orderId=pending.order_id, timestamp=created_at, reason="risk_allowed_entry_candidate")


def advance_pending_entry_order(
    pending: PendingEntryOrder,
    bar: Mapping[str, Any],
    *,
    bar_index: int,
    risk_decisions: Sequence[Mapping[str, Any]] = (),
    pre_fill_check: Callable[[PendingEntryOrder, Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
    entry_price_bounds: StrategyEntryPriceBounds | None = None,
) -> tuple[PendingEntryOrder, OrderLifecycleEvent | None]:
    timestamp = _timestamp(bar.get("timestamp") or bar.get("end"))
    if pending.state != "PENDING_ORDER":
        return pending, None
    if pending.last_evaluated_timestamp == timestamp:
        return pending, None
    pending.last_evaluated_timestamp = timestamp
    mode, expected_open = _next_open_clock(pending.signal, pending.created_at)
    if mode == 'next_observed_open.v1' and bar_index <= pending.created_bar_index:
        return pending, None
    if expected_open is not None:
        observed_open = datetime.fromisoformat(timestamp.replace('Z','+00:00')).timestamp()
        if observed_open > expected_open and mode == 'exact_next_open.v1':
            pending.state = 'EXPIRED'
            return pending, _event(pending, timestamp, 'order.pending.expired', 'EXPIRED',
                'exact_next_bar_open_unavailable', trace={'expectedOpenEpoch':expected_open})
        if observed_open < expected_open:
            return pending, None
    reject = next(
        (
            item
            for item in risk_decisions
            if str(item.get("action") or "").upper()
            in {"REJECT", "REJECT_ORDER", "REJECT_PENDING_ORDER"}
        ),
        None,
    )
    if reject is not None:
        pending.state = "REJECTED"
        return pending, _event(
            pending,
            timestamp,
            "risk.pending_order.rejected",
            "REJECTED",
            str(reject.get("reason") or "risk_rejected"),
        )
    cancel = next((item for item in risk_decisions if str(item.get("action") or "").upper() == "CANCEL_PENDING_ORDER"), None)
    if cancel is not None:
        pending.state = "CANCELLED"
        return pending, _event(pending, timestamp, "risk.pending_order.cancelled", "CANCELLED", str(cancel.get("reason") or "risk_cancelled"))
    age_bars = bar_index - pending.created_bar_index
    age_seconds = (datetime.fromisoformat(timestamp.replace("Z", "+00:00")) - datetime.fromisoformat(pending.created_at.replace("Z", "+00:00"))).total_seconds()
    if (pending.max_age_bars is not None and age_bars >= pending.max_age_bars) or (pending.max_age_seconds is not None and age_seconds >= pending.max_age_seconds):
        pending.state = "EXPIRED"
        return pending, _event(pending, timestamp, "order.pending.expired", "EXPIRED", "pending_order_ttl_expired", trace={"ageBars": age_bars, "ageSeconds": age_seconds})
    if pre_fill_check is not None:
        rejection = pre_fill_check(pending, bar)
        if rejection is not None:
            pending.state = "REJECTED"
            return pending, _event(pending, timestamp, "order.entry.rejected", "REJECTED",
                str(rejection["reason"]), trace=dict(rejection.get("trace") or {}))
    if entry_price_bounds is not None:
        # Source signal references are frozen with the pending order. Raw open
        # is tested once; adverse slippage/structural SL remain owned by replay.
        if pending.order_type != "MKT":
            raise ValueError("strategy entry price bounds require a market next-open order")
        lower, upper = entry_price_bounds.resolve(pending.signal)
        raw_open = bar.get("open")
        if type(raw_open) not in (int, float) or not math.isfinite(raw_open):
            raise ValueError("strategy entry price bounds require a finite observed open")
        if (lower is not None and raw_open < lower) or (upper is not None and raw_open > upper):
            pending.state = "CANCELLED"
            return pending, _event(pending, timestamp, "order.pending.cancelled", "CANCELLED",
                "strategy_entry_price_outside_reference", trace={"price": raw_open,
                "minimumPrice": lower, "maximumPrice": upper, "priceBasis": "raw_next_open"})
    fill_price: float | None = None
    if pending.order_type == "MKT":
        fill_price = _observed_open_price(bar) if mode == "next_observed_open.v1" else float(bar["open"]) if entry_price_bounds is not None or pre_fill_check is not None else _number(bar.get("open") or bar.get("close"))
    elif pending.limit_price is not None:
        low, high = _number(bar.get("low")), _number(bar.get("high"))
        if pending.side == "BUY" and low is not None and low <= pending.limit_price:
            fill_price = pending.limit_price
        elif pending.side == "SELL" and high is not None and high >= pending.limit_price:
            fill_price = pending.limit_price
    if fill_price is None:
        return pending, None
    pending.state = "FILLED"
    return pending, _event(pending, timestamp, "order.entry.filled", "FILLED", "entry_price_touched", price=fill_price, trace={"intrabarPolicy": "entry_stop_target"})


def create_pending_exit_order(
    position: Mapping[str, Any],
    signal: Mapping[str, Any],
    *,
    order_spec: Mapping[str, Any],
    bar_index: int,
    timestamp: Any,
    quantity: float | None = None,
    next_open_schedule: StrategyNextOpenPolicy | None = None,
) -> tuple[PendingExitOrder, OrderLifecycleEvent]:
    if next_open_schedule is not None:
        signal = next_open_schedule.bind(signal, created_at=timestamp,
            symbol=str(position.get("symbol") or signal.get("symbol") or ""))
    defaults = order_spec.get("defaults") if isinstance(order_spec.get("defaults"), Mapping) else order_spec
    exit_defaults = order_spec.get("exit") if isinstance(order_spec.get("exit"), Mapping) else {}
    order_type = str(
        signal.get("orderType")
        or exit_defaults.get("orderType")
        or defaults.get("orderType")
        or "MKT"
    ).upper()
    order_type = "LMT" if order_type in {"LIMIT", "LMT"} else "MKT"
    position_side = str(position.get("side") or "").upper()
    if position_side not in {"LONG", "SHORT"}:
        raise ValueError("Pending exits require position.side LONG or SHORT.")
    requested_quantity = abs(
        quantity
        or _number(signal.get("effectiveQuantity") or signal.get("quantity"))
        or _number(position.get("quantity"))
        or 0.0
    )
    position_quantity = abs(_number(position.get("quantity")) or 0.0)
    if requested_quantity <= 0 or position_quantity <= 0:
        raise ValueError("Pending exits require a positive position and exit quantity.")
    requested_quantity = min(requested_quantity, position_quantity)
    limit = _number(signal.get("exitPrice") or signal.get("limitPrice") or signal.get("price"))
    if order_type == "LMT" and limit is None:
        raise ValueError("Limit exit orders require signal.exitPrice or signal.limitPrice.")
    created_at = _timestamp(timestamp)
    mode, _ = _next_open_clock(signal, created_at)
    if mode == 'next_observed_open.v1' and order_type != 'MKT':
        raise ValueError('observed_next_open_requires_market_order')
    pending = PendingExitOrder(
        orderId=_stable_order_id("exit", signal, bar_index, created_at),
        symbol=str(position.get("symbol") or signal.get("symbol") or "").strip().upper(),
        side="SELL" if position_side == "LONG" else "BUY",
        orderType=order_type,
        quantity=requested_quantity,
        limitPrice=limit if order_type == "LMT" else None,
        createdAt=created_at,
        createdBarIndex=bar_index,
        maxAgeBars=_int(signal.get("maxAgeBars") or exit_defaults.get("maxAgeBars")),
        maxAgeSeconds=_int(signal.get("maxAgeSeconds") or exit_defaults.get("maxAgeSeconds")),
        ownerRouteKey=position.get("ownerRouteKey"),
        entryRouteEpisodeId=position.get("entryRouteEpisodeId"),
        signal=dict(signal),
    )
    return pending, OrderLifecycleEvent(
        type="order.exit.pending.created",
        state="PENDING_ORDER",
        orderId=pending.order_id,
        timestamp=created_at,
        reason="exit_decision_confirmed",
        trace={"quantity": requested_quantity},
    )


def advance_pending_exit_order(
    pending: PendingExitOrder,
    bar: Mapping[str, Any],
    *,
    bar_index: int,
    risk_decisions: Sequence[Mapping[str, Any]] = (),
    fill_quantity: float | None = None,
) -> tuple[PendingExitOrder, OrderLifecycleEvent | None]:
    timestamp = _timestamp(bar.get("timestamp") or bar.get("end"))
    if pending.state not in {"PENDING_ORDER", "PARTIALLY_FILLED"}:
        return pending, None
    if pending.last_evaluated_timestamp == timestamp:
        return pending, None
    pending.last_evaluated_timestamp = timestamp
    mode, expected_open = _next_open_clock(pending.signal, pending.created_at)
    if mode == 'next_observed_open.v1' and bar_index <= pending.created_bar_index:
        return pending, None
    if expected_open is not None:
        observed_open = datetime.fromisoformat(timestamp.replace('Z','+00:00')).timestamp()
        if observed_open > expected_open and mode == 'exact_next_open.v1':
            # A reduce-only exit cannot be abandoned or retrospectively filled.
            # Missing its contracted quote makes this run technically invalid.
            metadata = pending.signal.get('metadata', {})
            binding = metadata.get('nextOpenScheduleBinding', {})
            raise NextOpenExecutionError('exact_next_bar_open_exit_unavailable',
                symbol=pending.symbol, barTime=timestamp,
                expectedOpenEpoch=expected_open, observedOpenEpoch=observed_open,
                signalCreatedAt=pending.created_at, orderId=pending.order_id,
                **{key: binding.get(key) for key in (
                    'scheduleId', 'scheduleHash', 'originalExpectedEpoch',
                    'resolvedExpectedEpoch', 'evidenceRef', 'closureStart', 'closureEnd')}
                if isinstance(binding, Mapping) else {})
        if observed_open < expected_open:
            return pending, None
    reject = next(
        (
            item
            for item in risk_decisions
            if str(item.get("action") or "").upper()
            in {"REJECT", "REJECT_ORDER", "REJECT_PENDING_ORDER"}
        ),
        None,
    )
    if reject is not None and pending.filled_quantity <= 0:
        pending.state = "REJECTED"
        return pending, _event(
            pending,
            timestamp,
            "order.exit.rejected",
            "REJECTED",
            str(reject.get("reason") or "exit_rejected"),
        )
    cancel = next(
        (item for item in risk_decisions if str(item.get("action") or "").upper() == "CANCEL_PENDING_ORDER"),
        None,
    )
    if cancel is not None:
        pending.state = "CANCELLED"
        return pending, _event(
            pending,
            timestamp,
            "order.exit.cancelled",
            "CANCELLED",
            str(cancel.get("reason") or "exit_cancelled"),
        )
    age_bars = bar_index - pending.created_bar_index
    age_seconds = (
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        - datetime.fromisoformat(pending.created_at.replace("Z", "+00:00"))
    ).total_seconds()
    if (
        pending.max_age_bars is not None
        and age_bars >= pending.max_age_bars
    ) or (
        pending.max_age_seconds is not None
        and age_seconds >= pending.max_age_seconds
    ):
        pending.state = "EXPIRED"
        return pending, _event(
            pending,
            timestamp,
            "order.exit.expired",
            "EXPIRED",
            "pending_exit_ttl_expired",
            trace={"ageBars": age_bars, "ageSeconds": age_seconds},
        )
    fill_price: float | None = None
    if pending.order_type == "MKT":
        fill_price = _observed_open_price(bar) if mode == "next_observed_open.v1" else _number(bar.get("open") or bar.get("close"))
    elif pending.limit_price is not None:
        low, high = _number(bar.get("low")), _number(bar.get("high"))
        if pending.side == "SELL" and high is not None and high >= pending.limit_price:
            fill_price = pending.limit_price
        elif pending.side == "BUY" and low is not None and low <= pending.limit_price:
            fill_price = pending.limit_price
    if fill_price is None:
        return pending, None
    requested_fill = (
        _number(fill_quantity)
        or _number(bar.get("exitFillQuantity"))
        or pending.remaining_quantity
    )
    actual_fill = min(max(requested_fill, 0.0), pending.remaining_quantity)
    if actual_fill <= 0:
        return pending, None
    pending.filled_quantity += actual_fill
    remaining = pending.remaining_quantity
    pending.state = "FILLED" if remaining <= 1e-12 else "PARTIALLY_FILLED"
    return pending, _event(
        pending,
        timestamp,
        "order.exit.filled" if pending.state == "FILLED" else "order.exit.partially_filled",
        pending.state,
        "exit_fill_confirmed",
        price=fill_price,
        trace={"fillQuantity": actual_fill, "remainingQuantity": remaining},
    )


def historical_bar_close_time(bar: Mapping[str, Any], timeframe: str) -> datetime:
    """Return the causal observation time for an OHLC bar-derived event.

    Historical runners only know that a stop, target, or close-based rule was
    observed somewhere inside a completed bar.  Recording that event at the
    bar's opening timestamp can create impossible zero-duration trades, so all
    historical runtimes use the explicit bar end or the declared timeframe's
    computed close.
    """

    start_value = bar.get("timestamp") or bar.get("time")
    start = _datetime(start_value) if start_value is not None else None
    explicit_end = bar.get("end")
    if explicit_end is not None:
        close = _datetime(explicit_end)
    else:
        seconds = workflow_timeframe_seconds(timeframe)
        if start is None:
            raise ValueError("Historical bar is missing a valid timestamp.")
        if seconds is None or seconds <= 0:
            raise ValueError(f"Historical bar has unsupported timeframe: {timeframe!r}.")
        close = start + timedelta(seconds=seconds)
    if start is not None and close <= start:
        raise ValueError("Historical bar end must be later than its start timestamp.")
    return close


def _event(pending: PendingEntryOrder | PendingExitOrder, timestamp: str, event_type: str, state: OrderLifecycleState, reason: str, *, price: float | None = None, trace: Mapping[str, Any] | None = None) -> OrderLifecycleEvent:
    return OrderLifecycleEvent(type=event_type, state=state, orderId=pending.order_id, timestamp=timestamp, price=price, reason=reason, trace=dict(trace or {}))


def _timestamp(value: Any) -> str:
    return _datetime(value).isoformat().replace("+00:00", "Z")


def _datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _number(value: Any) -> float | None:
    try: return float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError): return None


def _int(value: Any) -> int | None:
    try: return int(value) if value is not None else None
    except (TypeError, ValueError): return None


def _stable_order_id(kind: str, signal: Mapping[str, Any], bar_index: int, timestamp: str) -> str:
    explicit = str(
        signal.get("strategyIntentId")
        or signal.get("intentId")
        or signal.get("signalId")
        or ""
    ).strip()
    if explicit:
        token = explicit
    else:
        token = json.dumps(
            {
                "kind": kind,
                "signal": dict(signal),
                "barIndex": bar_index,
                "timestamp": timestamp,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"pending-{kind}-{digest}"

