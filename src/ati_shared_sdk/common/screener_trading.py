"""Shared, serializable Screener portfolio admission and fill state.

The caller owns transactional persistence and native order execution. This core
has no network, account switching, timers or broker authority. Historical and
live adapters supply the same observed prices, costs and actual fill events.
"""
from __future__ import annotations
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR
from typing import Callable
from zoneinfo import ZoneInfo


def amount(value) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("SCREENER_NONFINITE_AMOUNT")
    return result


def instant(value: str | datetime) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("SCREENER_TIMEZONE_REQUIRED")
    return result


@dataclass(frozen=True)
class ScreenerRiskPolicy:
    per_trade_loss: Decimal
    max_notional: Decimal
    max_positions: int
    daily_entries: int
    cooldown_seconds: int
    loss_count_stop: int
    account_daily_loss: Decimal
    max_stop_atr: Decimal
    max_chase_atr: Decimal
    timezone: str = "America/New_York"

    def __post_init__(self):
        for key in ("per_trade_loss", "max_notional", "account_daily_loss", "max_stop_atr", "max_chase_atr"):
            if amount(getattr(self, key)) <= 0:
                raise ValueError("SCREENER_RISK_POLICY_INVALID")
        for key in ("max_positions", "daily_entries", "loss_count_stop"):
            if type(getattr(self, key)) is not int or getattr(self, key) < 1:
                raise ValueError("SCREENER_CAPACITY_INVALID")
        if type(self.cooldown_seconds) is not int or self.cooldown_seconds < 0:
            raise ValueError("SCREENER_COOLDOWN_INVALID")
        ZoneInfo(self.timezone)


@dataclass
class ScreenerPortfolioLedger:
    """One policy scope across all selected symbols, never one budget per symbol."""
    policy: ScreenerRiskPolicy
    session_date: str
    entries: int = 0
    losses: int = 0
    cooldown_until: str | None = None
    stopped: bool = False
    stop_reason: str | None = None
    reservations: dict[str, dict] = field(default_factory=dict)
    positions: dict[str, dict] = field(default_factory=dict)
    processed_events: dict[str, dict] = field(default_factory=dict)
    terminal_intents: dict[str, str] = field(default_factory=dict)

    def _check_day(self, at):
        if instant(at).astimezone(ZoneInfo(self.policy.timezone)).date().isoformat() != self.session_date:
            raise ValueError("SCREENER_LEDGER_TRADING_DAY_MISMATCH")

    def reserve(self, *, intent_id: str, instrument_id: str, at: str, entry_price,
                stop_price, atr, confirmation_close, available_cash, account_net_pnl,
                round_trip_cost: Callable[[int], Decimal]) -> dict:
        """Reserve capacity using executable-price bounds and a native cost model.

        The estimator includes both entry/exit fees and slippage preparation.
        No default zero-cost or per-symbol capital fallback is permitted.
        """
        self._check_day(at)
        if not isinstance(intent_id, str) or not intent_id.strip() or not isinstance(instrument_id, str) or not instrument_id.strip():
            raise ValueError("SCREENER_ENTRY_IDENTITY_REQUIRED")
        price, stop, volatility = map(amount, (entry_price, stop_price, atr))
        fingerprint = dict(instrumentId=instrument_id, at=instant(at).isoformat(),
                           entryPrice=str(price), stopPrice=str(stop), atr=str(volatility),
                           confirmationClose=str(amount(confirmation_close)))
        if intent_id in self.reservations or intent_id in self.positions:
            prior = self.reservations.get(intent_id) or self.positions[intent_id]
            if any(prior.get(k) != v for k, v in fingerprint.items()):
                raise ValueError("SCREENER_ENTRY_IDEMPOTENCY_CONFLICT")
            return {"accepted": True, "reservation": dict(prior), "reused": True}
        if intent_id in self.terminal_intents:
            return {"accepted": False, "reason": "ENTRY_INTENT_ALREADY_TERMINAL"}
        if amount(account_net_pnl) <= -amount(self.policy.account_daily_loss):
            self.stopped = True
            self.stop_reason = "ACCOUNT_DAILY_LOSS_STOP"
        if self.stopped:
            return {"accepted": False, "reason": self.stop_reason or "PORTFOLIO_STOPPED"}
        if self.losses >= self.policy.loss_count_stop:
            return {"accepted": False, "reason": "DAILY_LOSS_COUNT_STOP"}
        if self.cooldown_until and instant(at) < instant(self.cooldown_until):
            return {"accepted": False, "reason": "LOSS_COOLDOWN"}
        if len(self.positions) + len(self.reservations) >= self.policy.max_positions:
            return {"accepted": False, "reason": "PORTFOLIO_POSITION_CAPACITY"}
        if self.entries + len(self.reservations) >= self.policy.daily_entries:
            return {"accepted": False, "reason": "PORTFOLIO_DAILY_ENTRY_CAPACITY"}
        if price <= stop or stop <= 0 or volatility <= 0:
            return {"accepted": False, "reason": "ENTRY_GEOMETRY_INVALID"}
        if price > amount(confirmation_close) + amount(self.policy.max_chase_atr) * volatility:
            return {"accepted": False, "reason": "ENTRY_PRICE_CHASE_LIMIT"}
        distance = price - stop
        if distance > amount(self.policy.max_stop_atr) * volatility:
            return {"accepted": False, "reason": "ENTRY_STOP_DISTANCE_LIMIT"}
        cash = max(Decimal(0), amount(available_cash))
        upper = int((min(cash, amount(self.policy.max_notional)) / price).to_integral_value(rounding=ROUND_FLOOR))
        def fits(quantity):
            costs = amount(round_trip_cost(quantity))
            if costs < 0:
                raise ValueError("SCREENER_NEGATIVE_COST_ESTIMATE")
            return quantity * distance + costs <= amount(self.policy.per_trade_loss) and quantity * price + costs <= cash
        low, high = 0, upper
        while low < high:
            middle = (low + high + 1) // 2
            if fits(middle):
                low = middle
            else:
                high = middle - 1
        if low == 0:
            return {"accepted": False, "reason": "ENTRY_BUDGET_INSUFFICIENT"}
        reservation = {**fingerprint, "quantity": low, "costPreparation": str(amount(round_trip_cost(low)))}
        self.reservations[intent_id] = reservation
        return {"accepted": True, "reservation": dict(reservation), "reused": False}

    def _event(self, event_id, value):
        if event_id in self.processed_events:
            if self.processed_events[event_id] != value:
                raise ValueError("SCREENER_FILL_IDEMPOTENCY_CONFLICT")
            return False
        return True

    def opening_fill(self, *, event_id: str, intent_id: str, quantity: int, at: str):
        self._check_day(at)
        value = dict(type="OPEN", intentId=intent_id, quantity=quantity, at=instant(at).isoformat())
        if not self._event(event_id, value):
            return
        reservation = self.reservations.get(intent_id)
        position = self.positions.get(intent_id)
        if reservation is None and position is None:
            raise ValueError("SCREENER_OPEN_WITHOUT_RESERVATION")
        if type(quantity) is not int or quantity < 1:
            raise ValueError("SCREENER_FILL_QUANTITY_INVALID")
        source = reservation or position
        previous = position.get("filledQuantity", 0) if position else 0
        if previous + quantity > source["quantity"]:
            raise ValueError("SCREENER_OVERFILL")
        if position is None:
            self.entries += 1
            position = {**source, "filledQuantity": 0, "remainingQuantity": 0, "unfilledQuantity": source["quantity"]}
            self.positions[intent_id] = position
        position["filledQuantity"] += quantity
        position["remainingQuantity"] += quantity
        position["unfilledQuantity"] -= quantity
        # Partially filled entries already occupy the same capacity slot.
        self.reservations.pop(intent_id, None)
        self.processed_events[event_id] = value

    def cancel_unfilled(self, intent_id: str):
        if self.reservations.pop(intent_id, None) is not None:
            self.terminal_intents[intent_id] = "CANCELLED_UNFILLED"
        position = self.positions.get(intent_id)
        if position is not None:
            position["unfilledQuantity"] = 0
            self._finish_if_flat(intent_id)

    def _finish_if_flat(self, intent_id):
        position = self.positions[intent_id]
        if position["remainingQuantity"] or position["unfilledQuantity"]:
            return
        self.positions.pop(intent_id)
        self.terminal_intents[intent_id] = "CLOSED"
        if amount(position["closedNetPnl"]) < 0:
            self.losses += 1
            self.cooldown_until = (instant(position["lastClosingAt"]) + timedelta(seconds=self.policy.cooldown_seconds)).isoformat()
            if self.losses >= self.policy.loss_count_stop:
                self.stopped = True
                self.stop_reason = "DAILY_LOSS_COUNT_STOP"

    def closing_fill(self, *, event_id: str, intent_id: str, quantity: int, net_pnl, at: str):
        self._check_day(at)
        value = dict(type="CLOSE", intentId=intent_id, quantity=quantity,
                     netPnl=str(amount(net_pnl)), at=instant(at).isoformat())
        if not self._event(event_id, value):
            return
        position = self.positions.get(intent_id)
        if position is None or type(quantity) is not int or not 0 < quantity <= position["remainingQuantity"]:
            raise ValueError("SCREENER_CLOSE_QUANTITY_INVALID")
        position["remainingQuantity"] -= quantity
        position["closedNetPnl"] = str(amount(position.get("closedNetPnl", "0")) + amount(net_pnl))
        position["lastClosingAt"] = instant(at).isoformat()
        self._finish_if_flat(intent_id)
        self.processed_events[event_id] = value

    def snapshot(self):
        result = asdict(self)
        result["policy"] = {k: str(v) if isinstance(v, Decimal) else v for k, v in result["policy"].items()}
        return {"schemaVersion": "screener-portfolio-ledger.v1", **result}

    @classmethod
    def restore(cls, value):
        value = dict(value)
        if value.pop("schemaVersion", None) != "screener-portfolio-ledger.v1":
            raise ValueError("SCREENER_LEDGER_SCHEMA_UNSUPPORTED")
        policy = dict(value.pop("policy"))
        for key in ("per_trade_loss", "max_notional", "account_daily_loss", "max_stop_atr", "max_chase_atr"):
            policy[key] = amount(policy[key])
        return cls(policy=ScreenerRiskPolicy(**policy), **value)
