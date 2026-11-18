"""Actual round cash, including attributed native retirements and stock exits."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_value as D, digest, utc_datetime
from .delivery_close import DeliveryCloseRequest
from .delivery_lots import OwnedDeliveryLot
from .errors import require
from .ledger import project_cashflows
from .lifecycle_allocation import LifecycleLotAttribution
from .models import ExecutionTarget


class RoundLifecycleEffect(EvidenceModel):
    context: ExecutionTarget
    source: Identifier
    activity_id: Identifier
    event_ref: Hash
    revision: int = Field(ge=1)
    kind: Literal['EXERCISE', 'ASSIGNMENT', 'EXPIRATION']
    effective_at: str | None
    effective_date: str | None
    attributions: list[LifecycleLotAttribution] = Field(min_length=1, max_length=1000)

    @model_validator(mode='after')
    def original_identity(self):
        require(self.event_ref == digest([self.source, self.activity_id, self.revision])
                and len({item.lot_id for item in self.attributions}) == len(self.attributions)
                and (self.effective_at is None) != (self.effective_date is None),
                'PERFORMANCE_LIFECYCLE_INVALID', 'Retain one current native revision and its original time precision.')
        if self.effective_at:
            utc_datetime(self.effective_at)
        if self.effective_date:
            require(date.fromisoformat(self.effective_date).isoformat() == self.effective_date,
                    'PERFORMANCE_LIFECYCLE_INVALID', 'Native lifecycle date is invalid.')
        for item in self.attributions:
            D(item.cash_delta)
        return self


class DeliveryExitExecution(EvidenceModel):
    fill_id: Identifier
    broker_execution_id: Identifier
    quantity: int = Field(ge=1, le=2**53-1)
    price: str
    effective_at: str
    fee_cash: str | None
    fee_status: Literal['UNKNOWN', 'PROVISIONAL', 'FINAL']

    @model_validator(mode='after')
    def actual_fill(self):
        require(D(self.price) >= 0 and (self.fee_cash is None) == (self.fee_status == 'UNKNOWN'),
                'PERFORMANCE_STOCK_INVALID', 'Stock fill needs an actual price and explicit fee quality.')
        if self.fee_cash is not None:
            D(self.fee_cash)
        utc_datetime(self.effective_at)
        return self


class DeliveryExitFacts(EvidenceModel):
    request: DeliveryCloseRequest
    lot: OwnedDeliveryLot
    order_id: int | None = Field(default=None, ge=1)
    phase: Literal['PENDING', 'RESERVED', 'SETTLED']
    closed_shares: int = Field(ge=0)
    settlement_ref: Hash | None
    executions: list[DeliveryExitExecution] = Field(max_length=10000)

    @model_validator(mode='after')
    def same_delivery(self):
        require((self.request.lot_id, self.request.basket_id, self.request.round_id) ==
                (self.lot.lot_id, self.lot.basket_id, self.lot.round_id)
                and self.closed_shares <= self.request.quantity <= abs(self.lot.signed_delivered_shares)
                and ((self.phase == 'SETTLED') == (self.settlement_ref is not None))
                and (self.phase == 'PENDING' or self.order_id is not None)
                and len({item.fill_id for item in self.executions}) == len(self.executions)
                and len({item.broker_execution_id for item in self.executions}) == len(self.executions)
                and sum(item.quantity for item in self.executions) == self.closed_shares
                and (self.phase == 'SETTLED' or not self.executions),
                'PERFORMANCE_STOCK_INVALID', 'Actual stock executions must retain their settled delivery allocation.')
        return self


@dataclass(frozen=True)
class RoundCashProjection:
    entry_cashflow: Decimal
    option_exit_cashflow: Decimal
    lifecycle_cashflow: Decimal
    delivery_exit_cashflow: Decimal
    exit_cashflow: Decimal
    fees_cash: Decimal | None
    net_cashflow: Decimal | None
    fees_final: bool
    missing_fee_fill_ids: tuple[str, ...]
    quantities: dict[str, int]
    fill_count: int
    total_traded_contracts: int
    stock_fill_count: int
    closed_stock_shares: int
    delivery_flat: bool
    quantities_agree: bool
    closing_at: str | None
    closing_ny_date: str | None
    known_fees_cash: Decimal


def project_round_cashflows(evidence):
    actions = {item.order_group.order_group_id: item.order_group.action for item in evidence.protection.groups}
    return project_execution_cashflows(evidence.fills, evidence.fee_revisions, actions=actions,
        lifecycle_effects=evidence.lifecycle_effects, delivery_exits=evidence.delivery_exits,
        delivery_lots=evidence.delivery_lots, owned_lots=evidence.protection.lots,
        external_closes=getattr(evidence, 'external_closes', ()))


def project_execution_cashflows(fills, fee_revisions, *, actions, lifecycle_effects, delivery_exits,
                               delivery_lots, owned_lots=None, external_closes=()):
    """One monetary algorithm for private Orders facts and public research facts."""
    options = project_cashflows(fills, fee_revisions, group_actions=actions)
    quantities = dict(options.quantities)
    lifecycle, stock_cash, stock_fees = Decimal(0), Decimal(0), Decimal(0)
    missing = list(options.missing_fee_fill_ids)
    final = options.fees_final
    times = [fill.effective_at for fill in fills if not fill.is_bust and actions[fill.order_group_id] != 'OPEN']
    dates = []
    stock_count = shares = 0
    external_cash = Decimal(0)
    external_contracts = 0
    with localcontext() as ctx:
        ctx.prec = 160
        for close in external_closes:
            fact = close.execution
            quantity = fact.contracts if fact.side == 'BUY' else -fact.contracts
            quantities[fact.contract_id] = quantities.get(fact.contract_id, 0) + quantity
            external_cash -= quantity * D(fact.price) * fact.multiplier
            external_contracts += fact.contracts
            times.append(fact.effective_at)
            missing.append(close.execution_key)
            final = False
        for effect in lifecycle_effects:
            for item in effect.attributions:
                quantities[item.contract_id] = quantities.get(item.contract_id, 0) + item.signed_option_contracts_delta
                lifecycle += D(item.cash_delta)
            if effect.effective_at:
                times.append(effect.effective_at)
            else:
                dates.append(effect.effective_date)
        for exit in delivery_exits:
            direction = 1 if exit.lot.signed_delivered_shares > 0 else -1
            for fill in exit.executions:
                stock_cash += direction * fill.quantity * D(fill.price)
                times.append(fill.effective_at)
                shares += fill.quantity
                stock_count += 1
                if fill.fee_cash is None:
                    missing.append(fill.fill_id)
                    final = False
                else:
                    stock_fees += D(fill.fee_cash)
                    final &= fill.fee_status == 'FINAL'
        latest_fees = {}
        for fee in fee_revisions:
            if fee.fill_id not in latest_fees or fee.revision > latest_fees[fee.fill_id].revision:
                latest_fees[fee.fill_id] = fee
        known_fees = sum((D(fee.fee_cash) for fee in latest_fees.values()), Decimal(0)) + stock_fees
        option_exit = options.exit_cashflow + external_cash
        exit_cash = option_exit + lifecycle + stock_cash
        fees = options.fees_cash + stock_fees if not missing else None
        net = options.entry_cashflow + exit_cash - fees if fees is not None else None
    owned = {}
    for lot in owned_lots or []:
        owned[lot.contract_id] = owned.get(lot.contract_id, 0) + lot.signed_remaining_contracts
    agree = owned_lots is None or all(quantities.get(key, 0) == owned.get(key, 0) for key in quantities.keys() | owned.keys())
    delivery_flat = not any(lot.signed_remaining_shares or lot.reserved_close_shares for lot in delivery_lots)
    delivery_flat &= all(item.phase == 'SETTLED' for item in delivery_exits)
    ny = ZoneInfo('America/New_York')
    exact = max(times, key=utc_datetime) if times else None
    exact_day = utc_datetime(exact).astimezone(ny).date().isoformat() if exact else None
    closing_day = max(dates + ([exact_day] if exact_day else []), default=None)
    # A date-only retirement on the latest day cannot supply an exact close
    # time. Do not substitute allocation/observation time or local midnight.
    closing_at = exact if exact_day and all(day < exact_day for day in dates) else None
    return RoundCashProjection(options.entry_cashflow, option_exit, lifecycle, stock_cash, exit_cash,
        fees, net, final, tuple(sorted(missing)), quantities, options.fill_count + len(external_closes),
        options.total_traded_contracts + external_contracts,
        stock_count, shares, delivery_flat, agree, closing_at, closing_day, known_fees)
