"""Exact option economics used by research and execution, without I/O."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR, localcontext
from typing import Iterable, Literal, Mapping
from zoneinfo import ZoneInfo

from .canonical import decimal_string, decimal_value as D, digest, utc_datetime
from .errors import require
from .models import EconomicLeg, ExecutionLeg, ExecutionTarget, Quote
from .semantics import validate_legs

ZERO = Decimal(0)


def _legs(legs: Iterable[EconomicLeg]) -> tuple[EconomicLeg, ...]:
    result = tuple(legs)
    require(bool(result), "CONTRACT_MISMATCH", "At least one leg is required.")
    validate_legs([leg.model_dump(mode="json", by_alias=True) for leg in result])
    return result


def _exact(value: Decimal) -> Decimal:
    decimal_string(value)
    return value


def account_identity(target: ExecutionTarget) -> str:
    """Budget and financial dedupe key, stable across profiles and generations."""
    return digest([target.broker, target.environment, target.account_id])


def execution_legs(legs: Iterable[EconomicLeg], action: Literal["OPEN", "CLOSE"]) -> list[ExecutionLeg]:
    require(action in ("OPEN", "CLOSE"), "ORDER_DIRECTION_INVALID", "Expected whole-group OPEN or CLOSE.")
    result = []
    for leg in _legs(legs):
        buying = leg.ratio > 0 if action == "OPEN" else leg.ratio < 0
        side = "BUY" if buying else "SELL"
        result.append(ExecutionLeg(leg_id=leg.leg_id, contract_id=leg.contract.contract_id,
                                  ratio_qty=abs(leg.ratio), side=side,
                                  position_intent=f"{side}_TO_{action}"))
    return result


def signed_net(legs: Iterable[EconomicLeg], prices: Mapping[str, str]) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 160
        total = ZERO
        for leg in _legs(legs):
            require(leg.contract.contract_id in prices, "QUOTE_MISSING", "Every leg needs a premium.")
            price = D(prices[leg.contract.contract_id])
            require(price >= 0, "QUOTE_INVALID", "Individual leg premiums cannot be negative.")
            total += leg.ratio * price
        return _exact(total)


def order_cashflow(signed_price: str, groups: int, multiplier: int = 100) -> Decimal:
    require(type(groups) is int and groups > 0 and type(multiplier) is int and multiplier > 0,
            "QUANTITY_INVALID", "Groups and multiplier must be positive integers.")
    with localcontext() as ctx:
        ctx.prec = 160
        return _exact(-D(signed_price) * groups * multiplier)


@dataclass(frozen=True)
class QuoteValue:
    value: Decimal | None
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    as_of: datetime | None


def quote_value(legs: Iterable[EconomicLeg], quotes: Iterable[Quote], *, now: datetime,
                purpose: Literal["ENTRY", "CLOSE", "LIQUIDATION", "RESEARCH"],
                max_age_ms: int = 3000, max_leg_skew_ms: int = 1000,
                allowed_sources: frozenset[tuple[str, str]], actual: Mapping[str, int] | None = None,
                execution_target: ExecutionTarget | None = None) -> QuoteValue:
    """Price all legs from one coherent, authorized source; missing stays missing.

    Entitlement is independently checked by the caller. The explicit source
    allowlist prevents an indicative/research quote being silently upgraded.
    Reference pricing requires an explicit adapter declaration, retains its
    original quality and warns the caller. Account environment is not a feature gate.
    Liquidation and research may value a zero bid conservatively. A closing
    order needs a positive bid on each leg it sells, or a positive ask on
    each leg it buys.
    When actual is supplied, value is the liquidation premium for owned contract
    quantities, including residual/opposite exposure; flat legs need no quote.
    Multiply by the common contract multiplier to obtain liquidation cash.
    """
    require(now.tzinfo is not None, "TIME_INVALID", "Valuation clock must be timezone-aware.")
    require(purpose in ("ENTRY", "CLOSE", "LIQUIDATION", "RESEARCH"), "SPEC_INVALID", "Unknown valuation purpose.")
    require(max_age_ms > 0 and max_leg_skew_ms >= 0, "SPEC_INVALID", "Invalid quote age limits.")
    legs = _legs(legs)
    if actual is not None:
        require(purpose == "LIQUIDATION", "SPEC_INVALID", "Actual inventory is a liquidation input only.")
        split_inventory(legs, actual)
    quotes = tuple(quotes)
    by_id = {q.contract_id: q for q in quotes}
    require(len(by_id) == len(quotes), "QUOTE_CONFLICT", "Duplicate quote identity.")
    reasons, warnings, times, sources, prices = [], [], [], set(), {}
    for leg in legs:
        ratio = leg.ratio if actual is None else actual.get(leg.leg_id, 0)
        if ratio == 0:
            continue
        q = by_id.get(leg.contract.contract_id)
        if q is None:
            reasons.append(f"QUOTE_MISSING:{leg.leg_id}")
            continue
        at = utc_datetime(q.as_of)
        received = utc_datetime(q.received_at)
        times.append(at)
        sources.add((q.provider, q.feed))
        if (q.provider, q.feed) not in allowed_sources:
            reasons.append(f"DATA_ENTITLEMENT_DENIED:{leg.leg_id}")
        reference_allowed = (isinstance(execution_target, ExecutionTarget)
            and q.reference_pricing_allowed is True and q.provider == execution_target.broker
            and q.quality == 'RESEARCH_ONLY')
        if purpose != 'RESEARCH' and reference_allowed:
            warnings.append(f'INDICATIVE_REFERENCE:{leg.leg_id}')
        if purpose != "RESEARCH" and (
                (not reference_allowed and (q.quality != "EXECUTABLE" or q.feed.upper() == "INDICATIVE"))
                or q.provider == "SYNTHETIC" or q.feed.upper() in {"DELAYED", "FROZEN"}):
            reasons.append(f"QUOTE_NOT_EXECUTABLE:{leg.leg_id}")
        if q.quality in ("STALE", "MISSING", "CROSSED"):
            reasons.append(f"QUOTE_{q.quality}:{leg.leg_id}")
        if at > now or received > now or at > received:
            reasons.append(f"QUOTE_FUTURE:{leg.leg_id}")
        if now - at > timedelta(milliseconds=max_age_ms):
            reasons.append(f"QUOTE_STALE:{leg.leg_id}")
        if q.bid is None or q.ask is None:
            reasons.append(f"QUOTE_MISSING:{leg.leg_id}")
            continue
        bid, ask = D(q.bid), D(q.ask)
        if bid > ask or ask <= 0:
            reasons.append(f"QUOTE_CROSSED:{leg.leg_id}")
        if bid == 0:
            requires_bid = purpose == "ENTRY" or (purpose == "CLOSE" and ratio > 0)
            (reasons if requires_bid else warnings).append(f"ZERO_BID:{leg.leg_id}")
        if purpose != "RESEARCH" and (q.bid_size is None or q.ask_size is None or q.ask_size <= 0 or
                                       (bid > 0 and q.bid_size <= 0)):
            reasons.append(f"QUOTE_SIZE_MISSING:{leg.leg_id}")
        opening = purpose in ("ENTRY", "RESEARCH")
        price = ask if (ratio > 0 if opening else ratio < 0) else bid
        prices[q.contract_id] = decimal_string(price)
    if len(sources) > 1:
        reasons.append("QUOTE_SOURCE_MISMATCH")
    if times and max(times) - min(times) > timedelta(milliseconds=max_leg_skew_ms):
        reasons.append("QUOTE_LEG_SKEW")
    value = None
    if not reasons:
        if actual is None:
            value = signed_net(legs, prices)
        else:
            with localcontext() as ctx:
                ctx.prec = 160
                value = _exact(sum((actual.get(leg.leg_id, 0) * D(prices[leg.contract.contract_id])
                    for leg in legs if actual.get(leg.leg_id, 0)), ZERO))
    return QuoteValue(value, tuple(sorted(set(reasons))), tuple(sorted(set(warnings))), min(times) if times else None)


def liquidation_has_depth(legs, quotes, actual):
    """Check displayed depth on the side that would reduce each held leg."""
    by_contract = {quote.contract_id: quote for quote in quotes}
    for leg in legs:
        held = actual.get(leg.leg_id, 0)
        if not held:
            continue
        quote = by_contract.get(leg.contract.contract_id)
        if quote is None:
            return False
        price, size = (quote.bid, quote.bid_size) if held > 0 else (quote.ask, quote.ask_size)
        if price is None or D(price) <= 0 or size is None or size < abs(held):
            return False
    return True


@dataclass(frozen=True)
class ExpiryRisk:
    max_loss_cash: Decimal | None
    unbounded: bool
    worst_underlying: Decimal | None
    tail_slope: Decimal


def expiry_risk(legs: Iterable[EconomicLeg], *, entry_signed_price: str, groups: int,
                total_fee_bound_cash: str = "0") -> ExpiryRisk:
    legs = _legs(legs)
    require(type(groups) is int and groups > 0, "QUANTITY_INVALID", "Groups must be positive.")
    fee_bound = D(total_fee_bound_cash)
    require(fee_bound >= 0, "SPEC_INVALID", "Conservative fee bound cannot be negative.")
    with localcontext() as ctx:
        ctx.prec = 160
        multiplier = legs[0].contract.multiplier
        cash = -D(entry_signed_price) * groups * multiplier - fee_bound
        tail = Decimal(sum(leg.ratio for leg in legs if leg.contract.right == "C") * groups * multiplier)
        if tail < 0:
            return ExpiryRisk(None, True, None, tail)
        points = sorted({ZERO, *(D(leg.contract.strike) for leg in legs)})
        outcomes = []
        for spot in points:
            payoff = ZERO
            for leg in legs:
                intrinsic = spot - D(leg.contract.strike) if leg.contract.right == "C" else D(leg.contract.strike) - spot
                payoff += max(ZERO, intrinsic) * leg.ratio * multiplier * groups
            outcomes.append((payoff + cash, spot))
        worst, spot = min(outcomes)
        return ExpiryRisk(_exact(max(ZERO, -worst)), False, spot, tail)


@dataclass(frozen=True)
class LegInventory:
    matched_groups: int
    residual: dict[str, int]


def split_inventory(legs: Iterable[EconomicLeg], actual: Mapping[str, int]) -> LegInventory:
    legs = _legs(legs)
    require(set(actual) <= {leg.leg_id for leg in legs}, "CONTRACT_MISMATCH", "Inventory contains unknown legs.")
    require(all(type(quantity) is int for quantity in actual.values()), "QUANTITY_INVALID", "Inventory must contain integer contracts.")
    counts = []
    for leg in legs:
        quantity = actual.get(leg.leg_id, 0)
        counts.append(abs(quantity) // abs(leg.ratio) if quantity * leg.ratio >= 0 else 0)
    matched = min(counts)
    residual = {leg.leg_id: actual.get(leg.leg_id, 0) - matched * leg.ratio for leg in legs}
    return LegInventory(matched, {key: value for key, value in residual.items() if value != 0})


@dataclass(frozen=True)
class PortfolioGreeks:
    delta_shares: Decimal
    gamma_shares_per_dollar: Decimal
    vega_cash_per_vol_point: Decimal
    theta_cash_per_day: Decimal


def portfolio_greeks(legs: Iterable[EconomicLeg], actual: Mapping[str, int], quotes: Iterable[Quote],
                     *, now: datetime, max_age_ms: int = 3000, max_leg_skew_ms: int = 1000) -> PortfolioGreeks:
    legs = _legs(legs)
    split_inventory(legs, actual)
    require(now.tzinfo is not None and max_age_ms > 0 and max_leg_skew_ms >= 0,
            "TIME_INVALID", "Greeks need an aware clock and valid freshness bounds.")
    quotes = tuple(quotes)
    by_id = {q.contract_id: q for q in quotes}
    require(len(by_id) == len(quotes), "QUOTE_CONFLICT", "Duplicate Greek identity.")
    sources, times = set(), []
    fields = ("delta", "gamma", "vega_per_vol_point", "theta_per_day")
    with localcontext() as ctx:
        ctx.prec = 160
        totals = [ZERO] * 4
        for leg in legs:
            quantity = actual.get(leg.leg_id, 0)
            if quantity == 0:
                continue
            quote = by_id.get(leg.contract.contract_id)
            require(quote is not None and quote.greeks_source is not None and quote.greeks_as_of is not None,
                    "GREEKS_MISSING", "Every exposed leg needs identified Greeks.")
            at = utc_datetime(quote.greeks_as_of)
            require(timedelta(0) <= now - at <= timedelta(milliseconds=max_age_ms), "GREEKS_STALE", "Greek inputs are stale or in the future.")
            sources.add((quote.provider, quote.feed, quote.greeks_source))
            times.append(at)
            for index, field in enumerate(fields):
                value = getattr(quote, field)
                require(value is not None, "GREEKS_MISSING", f"Missing {field}.")
                totals[index] += D(value) * quantity * leg.contract.multiplier
        require(len(sources) <= 1, "GREEKS_SOURCE_MISMATCH", "Cannot mix Greek sources/models.")
        require(not times or max(times) - min(times) <= timedelta(milliseconds=max_leg_skew_ms), "GREEKS_STALE", "Greek cross-leg skew exceeds policy.")
        return PortfolioGreeks(*(_exact(value) for value in totals))


def conservative_limit(raw_signed_limit: str, tick: str) -> Decimal:
    step = D(tick)
    require(step > 0, "PRICE_TICK_UNKNOWN", "A certified positive net tick is required.")
    with localcontext() as ctx:
        ctx.prec = 160
        return _exact((D(raw_signed_limit) / step).to_integral_value(rounding=ROUND_FLOOR) * step)


def quote_boundary_limit(crossing_value: str, *, adverse_buffer: str, certified_net_tick: str) -> Decimal:
    """T01 quote boundary; buffer is included once, before conservative rounding."""
    buffer = D(adverse_buffer)
    require(buffer >= 0, "SPEC_INVALID", "Adverse buffer cannot be negative.")
    with localcontext() as ctx:
        ctx.prec = 160
        return conservative_limit(decimal_string(D(crossing_value) + buffer), certified_net_tick)


@dataclass(frozen=True)
class SessionDeadlines:
    trade_date: str
    due_at: datetime
    entry_deadline: datetime


def session_deadlines(*, session_open: datetime, session_close: datetime, broker_cutoff: datetime,
                      last_trade_at: datetime, target_at: datetime | None = None,
                      close_buffer_seconds: int = 900, broker_buffer_seconds: int = 900,
                      entry_buffer_seconds: int = 900) -> SessionDeadlines:
    """Intersect supplied, verified calendar facts; never infer expiry at 16:00."""
    values = [session_open, session_close, broker_cutoff, last_trade_at]
    if target_at is not None:
        values.append(target_at)
    require(all(isinstance(value, datetime) and value.tzinfo is not None for value in values), "CALENDAR_INCOMPLETE", "All calendar facts must be known and timezone-aware.")
    require(all(type(value) is int and value >= 0 for value in (close_buffer_seconds, broker_buffer_seconds, entry_buffer_seconds)), "SPEC_INVALID", "Buffers must be nonnegative integer seconds.")
    due = min(session_close - timedelta(seconds=close_buffer_seconds),
              broker_cutoff - timedelta(seconds=broker_buffer_seconds),
              last_trade_at - timedelta(seconds=close_buffer_seconds))
    if target_at is not None:
        due = min(due, target_at)
    deadline = due - timedelta(seconds=entry_buffer_seconds)
    require(session_open < deadline < due <= session_close, "ENTRY_WINDOW_CLOSED", "No eligible entry window remains.")
    return SessionDeadlines(session_open.astimezone(ZoneInfo("America/New_York")).date().isoformat(), due, deadline)
