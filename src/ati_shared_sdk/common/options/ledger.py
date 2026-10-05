"""Deterministic cash/quantity projection of immutable leg executions and revisions.

Persistence, raw broker feeds, account scoping, owned lots, and reconciliation
are Orders responsibilities. Parent order summaries are deliberately not inputs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Iterable, Mapping

from .canonical import decimal_string, decimal_value as D, digest
from .errors import require
from .models import FeeRevision, Fill


@dataclass(frozen=True)
class CashProjection:
    entry_cashflow: Decimal
    exit_cashflow: Decimal
    fees_cash: Decimal | None
    net_cashflow: Decimal | None
    fees_final: bool
    missing_fee_fill_ids: tuple[str, ...]
    quantities: dict[str, int]
    total_traded_contracts: int
    fill_count: int


def project_cashflows(fills: Iterable[Fill], fees: Iterable[FeeRevision], *,
                      group_actions: Mapping[str, str]) -> CashProjection:
    latest_fills, seen_fills, identity_by_id, by_execution = {}, {}, {}, {}
    for fill in fills:
        identity = (fill.source, fill.broker_execution_id, fill.contract_id)
        # A correction may change economics, but may not move an execution to another order or leg.
        lineage = (fill.fill_id, fill.order_group_id, fill.leg_id, fill.multiplier)
        require(by_execution.setdefault(identity, lineage) == lineage, "FILL_IDENTITY_CONFLICT", "Execution has conflicting ownership.")
        require(identity_by_id.setdefault(fill.fill_id, identity) == identity, "FILL_IDENTITY_CONFLICT", "Fill ID points to multiple executions.")
        revision_key = (*identity, fill.revision)
        payload_hash = digest(fill.model_dump(mode="json", by_alias=True))
        require(seen_fills.setdefault(revision_key, payload_hash) == payload_hash, "CONTENT_HASH_CONFLICT", "Same execution revision has different contents.")
        if identity not in latest_fills or fill.revision > latest_fills[identity].revision:
            latest_fills[identity] = fill
    latest_fees, seen_fees = {}, {}
    for fee in fees:
        require(fee.fill_id in identity_by_id, "FEE_FILL_UNKNOWN", "Fee must reference a known execution.")
        key = (fee.fill_id, fee.revision)
        payload_hash = digest(fee.model_dump(mode="json", by_alias=True))
        require(seen_fees.setdefault(key, payload_hash) == payload_hash, "CONTENT_HASH_CONFLICT", "Same fee revision has different contents.")
        if fee.fill_id not in latest_fees or fee.revision > latest_fees[fee.fill_id].revision:
            latest_fees[fee.fill_id] = fee
    with localcontext() as ctx:
        ctx.prec = 160
        entry = exit_cash = fee_total = Decimal(0)
        quantities, missing = {}, []
        final = True
        traded = count = 0
        for fill in latest_fills.values():
            require(fill.order_group_id in group_actions and group_actions[fill.order_group_id] in ("OPEN", "CLOSE", "REDUCE_RESIDUAL"),
                    "FILL_GROUP_UNKNOWN", "Execution requires its authoritative order-group action.")
            fee = latest_fees.get(fill.fill_id)
            if fee is None:
                missing.append(fill.fill_id)
                final = False
            else:
                fee_total += D(fee.fee_cash)
                final &= fee.status == "FINAL"
            if fill.is_bust:
                # Keep any actual commission charge/rebate; a trade bust is not evidence of a fee reversal.
                continue
            signed_qty = fill.contracts if fill.side == "BUY" else -fill.contracts
            cash = -signed_qty * fill.multiplier * D(fill.price)
            if group_actions[fill.order_group_id] == "OPEN":
                entry += cash
            else:
                exit_cash += cash
            quantities[fill.contract_id] = quantities.get(fill.contract_id, 0) + signed_qty
            traded += fill.contracts
            count += 1
        known_fees = None if missing else fee_total
        net = None if missing else entry + exit_cash - fee_total
        for value in (entry, exit_cash, known_fees, net):
            if value is not None:
                decimal_string(value)
        return CashProjection(entry, exit_cash, known_fees, net, final,
                              tuple(sorted(missing)), quantities, traded, count)
