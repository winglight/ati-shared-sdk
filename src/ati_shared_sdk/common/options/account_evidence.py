"""Account-owned evidence and comparison against Orders-owned lots.

These API envelopes complement the frozen execution schema. They never create
lots, infer fills from position changes, or net different baskets together.
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, model_serializer

from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .errors import require
from .models import CanonicalContract, ExecutionTarget

Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Quantity = Annotated[int, Field(ge=-(2**53 - 1), le=2**53 - 1)]


class EvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def account_key(target: ExecutionTarget) -> str:
    return digest([target.broker, target.environment, target.account_id])


def execution_account_key(target: ExecutionTarget) -> str:
    return digest([target.broker, target.environment, target.account_id, target.profile_id])


class OptionAccountCapabilities(EvidenceModel):
    execution_target: ExecutionTarget
    approval_status: Literal["ALLOWED", "DENIED", "UNKNOWN"]
    approval_level: str | None
    permitted_structures: list[str] = Field(max_length=32)
    trading_entitlement: Literal["ALLOWED", "DENIED", "UNKNOWN"]
    data_entitlement: Literal["ALLOWED", "DENIED", "UNKNOWN"]
    lifecycle_support: Literal["SUPPORTED", "UNSUPPORTED", "UNKNOWN"]
    bp_semantics: Literal["OPTIONS_BUYING_POWER", "AVAILABLE_FUNDS", "UNKNOWN"]
    snapshot_at: str
    valid_until: str
    source_ref: Identifier
    readiness_reasons: list[str] = Field(max_length=100)
    approval_authority: Literal["ACCOUNT_OBSERVATION", "ORDER_VALIDATION"] | None = None
    trading_authority: Literal["ACCOUNT_OBSERVATION", "ORDER_VALIDATION"] | None = None
    advisory_reasons: list[str] | None = Field(default=None, max_length=100)

    @model_serializer(mode="wrap")
    def legacy_wire(self, handler):
        payload = handler(self)
        for name in ("approval_authority", "trading_authority", "advisory_reasons"):
            if getattr(self, name) is None:
                payload.pop(name, None)
        return payload

    @property
    def broker_decides_approval(self) -> bool:
        """Adapter declares when formal native order validation owns approval."""
        return self.approval_authority == "ORDER_VALIDATION" and self.approval_status == "UNKNOWN"

    @property
    def trading_permission_available(self) -> bool:
        return self.trading_entitlement == "ALLOWED" or (
            self.trading_authority == "ORDER_VALIDATION" and self.trading_entitlement == "UNKNOWN")

    def permits_structure(self, structure: str) -> bool:
        from .semantics import SUPPORTED_STRUCTURES
        return structure in SUPPORTED_STRUCTURES and (self.broker_decides_approval or (
            self.approval_status == "ALLOWED" and structure in self.permitted_structures))

    @model_validator(mode="after")
    def validate_evidence(self):
        require(utc_datetime(self.snapshot_at) < utc_datetime(self.valid_until), "CAPABILITY_EXPIRED", "Account capability validity must be bounded.")
        require(self.approval_status == "ALLOWED" or not self.permitted_structures,
                "ACCOUNT_PERMISSION_INVALID", "Unknown or denied approval cannot permit structures.")
        return self


class BrokerPositionEvidence(EvidenceModel):
    contract: CanonicalContract
    broker_binding_id: Identifier
    broker_position_ref: Identifier
    signed_contracts: Quantity
    cost_basis_cash: str | None
    cost_basis_unit: Literal["CASH_TOTAL", "UNKNOWN"]
    average_premium_per_unit: str | None
    deliverable_hash: Hash
    raw_cost_ref: Identifier
    broker_as_of: str
    received_at: str

    @field_validator("cost_basis_cash", "average_premium_per_unit")
    @classmethod
    def exact_decimal(cls, value):
        return None if value is None else decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def validate_evidence(self):
        require(utc_datetime(self.broker_as_of) <= utc_datetime(self.received_at), "TIME_INVALID", "Position observation cannot precede broker time.")
        if self.cost_basis_unit == "UNKNOWN":
            require(self.cost_basis_cash is None and self.average_premium_per_unit is None,
                    "COST_BASIS_UNIT_UNKNOWN", "Unknown raw units cannot fabricate normalized costs.")
        else:
            require(self.cost_basis_cash is not None, "COST_BASIS_UNAVAILABLE", "CASH_TOTAL needs an exact cash value.")
            cash = decimal_value(self.cost_basis_cash)
            require((self.signed_contracts != 0 or cash == 0) and cash * self.signed_contracts >= 0,
                    "COST_BASIS_INVALID", "Carrying cost must have the sign of the actual position.")
            if self.average_premium_per_unit is not None:
                premium = decimal_value(self.average_premium_per_unit)
                require(premium >= 0, "COST_BASIS_INVALID", "Average premium must be nonnegative.")
                with localcontext() as ctx:
                    ctx.prec = 160
                    expected = premium * self.signed_contracts * self.contract.multiplier
                require(expected == decimal_value(self.cost_basis_cash), "COST_BASIS_INVALID", "Signed cost cash disagrees with contracts and multiplier.")
        return self


class OwnedLotEvidence(EvidenceModel):
    lot_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    contract_id: Identifier
    signed_remaining_contracts: Quantity
    source_ref: Identifier


class UnresolvedPositionEvidence(EvidenceModel):
    """Retain unsupported/adjusted/external contracts without guessing identity."""
    broker_position_ref: Identifier
    provider_contract_id: Identifier
    asset_type: str = Field(min_length=1, max_length=32)
    signed_quantity: str
    raw_ref: Identifier
    raw_payload_hash: Hash
    reason_codes: list[str] = Field(min_length=1, max_length=100)

    @field_validator("signed_quantity")
    @classmethod
    def exact_quantity(cls, value):
        return decimal_string(decimal_value(value))


class LifecycleEvidence(EvidenceModel):
    source: Identifier
    activity_id: Identifier
    revision: int = Field(ge=1, le=2**53 - 1)
    kind: Literal["EXERCISE", "ASSIGNMENT", "EXPIRATION", "DELIVERY", "CASH_ADJUSTMENT", "CORPORATE_ACTION"]
    contract_id: Identifier
    signed_option_contracts_delta: Quantity
    underlying: str = Field(min_length=1, max_length=64)
    delivered_shares: Quantity
    cash_delta: str
    currency: Literal["USD"]
    effective_at: str | None
    correction_of_revision: int | None = Field(ge=1)
    raw_ref: Identifier
    effective_date: str | None = None

    @model_serializer(mode="wrap")
    def preserve_timestamp_wire(self, handler):
        wire = handler(self)
        if self.effective_date is None:
            wire.pop("effective_date", None)
        return wire

    @field_validator("cash_delta")
    @classmethod
    def exact_decimal(cls, value):
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def validate_evidence(self):
        from datetime import date
        require((self.effective_at is None) != (self.effective_date is None),
                "LIFECYCLE_TIME_INVALID", "Use the broker's exact time or date without inventing a timestamp.")
        if self.effective_at is not None:
            utc_datetime(self.effective_at)
        if self.effective_date is not None:
            require(date.fromisoformat(self.effective_date).isoformat() == self.effective_date,
                    "LIFECYCLE_TIME_INVALID", "Lifecycle broker date is invalid.")
        require(self.correction_of_revision is None or self.correction_of_revision < self.revision,
                "LIFECYCLE_LINEAGE_INVALID", "Correction must reference an earlier revision.")
        return self

    @property
    def revision_ref(self) -> str:
        return digest([self.source, self.activity_id, self.revision])


class OrdersOwnershipEvidence(EvidenceModel):
    execution_target: ExecutionTarget
    checkpoint: Identifier
    as_of: str
    complete: bool
    lots: list[OwnedLotEvidence] = Field(max_length=10000)
    allocated_lifecycle_refs: list[Hash] = Field(max_length=10000)
    allocated_fee_refs: list[Hash] = Field(default_factory=list, max_length=10000)
    unresolved_order_refs: list[Identifier] = Field(max_length=10000)
    owned_order_refs: list[Identifier] = Field(default_factory=list, max_length=10000)
    quality_reasons: list[Identifier] = Field(default_factory=list, max_length=1000)

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        wire = handler(self)
        if not self.quality_reasons:
            wire.pop("quality_reasons", None)
        if not self.allocated_fee_refs:
            wire.pop("allocated_fee_refs", None)
        return wire

    @model_validator(mode="after")
    def validate_evidence(self):
        utc_datetime(self.as_of)
        require(len({lot.lot_id for lot in self.lots}) == len(self.lots), "OWNERSHIP_CONFLICT", "Duplicate owned lot ID.")
        require(len(set(self.owned_order_refs)) == len(self.owned_order_refs), "OWNERSHIP_CONFLICT", "Duplicate owned order reference.")
        require(len(set(self.allocated_fee_refs)) == len(self.allocated_fee_refs), "OWNERSHIP_CONFLICT", "Duplicate allocated fee reference.")
        require(not self.complete or not (self.quality_reasons or self.unresolved_order_refs),
                "OWNERSHIP_CONFLICT", "Unresolved ownership cannot claim completeness.")
        return self


class AccountFeeEvidence(EvidenceModel):
    source: Identifier
    activity_id: Identifier
    fee_subtype: Identifier | None
    fee_cash: str
    currency: Literal["USD"]
    effective_at: str | None
    effective_date: str | None
    broker_execution_id: Identifier | None
    raw_ref: Identifier

    @field_validator("fee_cash")
    @classmethod
    def exact_cash(cls, value):
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def validate_time(self):
        from datetime import date
        require((self.effective_at is None) != (self.effective_date is None),
                "FEE_TIME_INVALID", "Retain the native fee time or date.")
        if self.effective_at is not None: utc_datetime(self.effective_at)
        if self.effective_date is not None:
            require(date.fromisoformat(self.effective_date).isoformat() == self.effective_date,
                    "FEE_TIME_INVALID", "Invalid broker fee date.")
        return self

    @property
    def fee_key(self):
        return digest([self.source, self.activity_id])


class CashExecutionEvidence(EvidenceModel):
    source: Identifier
    activity_id: Identifier
    execution_id: Identifier
    broker_order_id: Identifier
    instrument_id: Identifier
    symbol: Identifier
    side: Literal["BUY", "SELL"]
    quantity: str
    price: str
    currency: Literal["USD"]
    effective_at: str
    activity_ref: Hash
    order_ref: Hash
    provider_id: Identifier | None = None

    @model_serializer(mode="wrap")
    def legacy_wire(self, handler):
        payload = handler(self)
        if self.provider_id is None:
            payload.pop("provider_id", None)
        return payload

    @model_validator(mode="after")
    def exact_execution(self):
        quantity = decimal_value(self.quantity)
        require(quantity > 0 and quantity == quantity.to_integral_value() and decimal_value(self.price) >= 0,
                "EXPOSURE_FILLS_INVALID", "Account execution requires exact whole-share economics.")
        # Each adapter validates its original native IDs before publication.
        # Runner and Account independently require provider_id to match the
        # authenticated connection before current facts enter storage.
        require(all(value == value.strip() and not any(char.isspace() for char in value)
                    for value in (self.source, self.activity_id, self.execution_id, self.broker_order_id, self.instrument_id)),
                "EXPOSURE_FILLS_INVALID", "Normalized identities cannot contain whitespace.")
        require(all(self.instrument_id.partition(':')[::2]) and
                (self.provider_id is None or self.instrument_id.startswith(self.provider_id + ':')),
                "EXPOSURE_FILLS_INVALID", "Stock identity must retain its declared provider namespace.")
        utc_datetime(self.effective_at)
        return self


class StockPositionEvidence(EvidenceModel):
    instrument_id: Identifier
    symbol: Identifier
    signed_quantity: str
    currency: Literal["USD"]
    raw_ref: Hash
    broker_as_of: str
    received_at: str

    @field_validator('signed_quantity')
    @classmethod
    def exact_quantity(cls,value):
        return decimal_string(decimal_value(value))

    @model_validator(mode='after')
    def exact_native(self):
        require(all(self.instrument_id.partition(':')[::2]) and not any(char.isspace() for char in self.instrument_id),
            'STOCK_INVENTORY_INVALID','Stock inventory needs an opaque namespaced asset identity.')
        require(utc_datetime(self.broker_as_of)<=utc_datetime(self.received_at),
            'TIME_INVALID','Stock received before observation.')
        return self


class StockInventoryEvidence(EvidenceModel):
    source: Identifier
    positions: list[StockPositionEvidence] = Field(max_length=10000)
    complete: bool
    reason_codes: list[Identifier] = Field(max_length=1000)
    as_of: str
    received_at: str
    raw_ref: Hash
    provider_id: Identifier | None = None

    @model_serializer(mode="wrap")
    def legacy_wire(self, handler):
        payload = handler(self)
        if self.provider_id is None:
            payload.pop("provider_id", None)
        return payload

    @model_validator(mode='after')
    def exact_collection(self):
        require(len({item.instrument_id for item in self.positions})==len(self.positions)
            and (not self.complete or not self.reason_codes),'STOCK_INVENTORY_INVALID',
            'Stock inventory must retain unique native assets and unresolved source status.')
        require(utc_datetime(self.as_of)<=utc_datetime(self.received_at),'TIME_INVALID','Stock inventory received before observation.')
        require(not any(char.isspace() for char in self.source) and
            len({item.instrument_id.partition(':')[0] for item in self.positions}) <= 1,
            'STOCK_INVENTORY_INVALID','One inventory must retain its exact source and provider namespace.')
        require(all((self.provider_id is None or item.instrument_id.startswith(self.provider_id + ':'))
            and utc_datetime(item.received_at)<=utc_datetime(self.received_at)
            and utc_datetime(item.broker_as_of)<=utc_datetime(self.as_of) for item in self.positions),
            'STOCK_INVENTORY_INVALID','Stock positions differ from enclosing native inventory.')
        return self


class BrokerAccountObservation(EvidenceModel):
    execution_target: ExecutionTarget
    recovery_context: ExecutionTarget | None = None
    snapshot_id: Identifier
    as_of: str
    received_at: str
    currency: Literal["USD"]
    equity_cash: str
    cash_available: str
    option_buying_power: str | None
    raw_broker_buying_power: dict[str, str]
    bp_semantics: Literal["OPTIONS_BUYING_POWER", "AVAILABLE_FUNDS", "UNKNOWN"]
    source_checkpoint: Identifier
    positions: list[BrokerPositionEvidence] = Field(max_length=10000)
    unresolved_positions: list[UnresolvedPositionEvidence] = Field(max_length=10000)
    open_order_refs: list[Identifier] = Field(max_length=10000)
    unowned_order_refs: list[Identifier] = Field(max_length=10000)
    lifecycle_events: list[LifecycleEvidence] = Field(max_length=10000)
    positions_complete: bool
    orders_complete: bool
    executions_complete: bool
    lifecycle_complete: bool
    quality_reasons: list[str] = Field(max_length=1000)
    fees: list[AccountFeeEvidence] = Field(default_factory=list, max_length=10000)
    fees_complete: bool = False
    fee_quality_reasons: list[Identifier] = Field(default_factory=list, max_length=1000)
    cash_executions: list[CashExecutionEvidence] = Field(default_factory=list, max_length=10000)
    stock_inventory: StockInventoryEvidence | None = None
    position_cost_required: bool = True
    advisory_quality_reasons: list[str] | None = Field(default=None, max_length=1000)
    result_source: Literal["ALPACA_TRADE_UPDATES"] | None = None

    @property
    def uses_position_subscription(self) -> bool:
        inventory = self.stock_inventory
        return (self.execution_target.broker == "IBKR" and inventory is not None
                and inventory.provider_id == "IBKR"
                and inventory.source in {"IB_POSITION_SUBSCRIPTION", "IB_ACCOUNT_PORTFOLIO_STREAM"})

    @property
    def uses_broker_callbacks(self) -> bool:
        return self.uses_position_subscription or self.result_source == 'ALPACA_TRADE_UPDATES'

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        wire = handler(self)
        if self.recovery_context is None:
            wire.pop('recovery_context', None)
        if self.advisory_quality_reasons is None:
            wire.pop("advisory_quality_reasons", None)
        if self.result_source is None:
            wire.pop("result_source", None)
        if self.position_cost_required:
            wire.pop('position_cost_required', None)
        if self.stock_inventory is None:
            wire.pop('stock_inventory',None)
        if not self.cash_executions:
            wire.pop("cash_executions", None)
        if not self.fees and not self.fees_complete and not self.fee_quality_reasons:
            wire.pop("fees", None)
            wire.pop("fees_complete", None)
            wire.pop("fee_quality_reasons", None)
        return wire

    @field_validator("equity_cash", "cash_available", "option_buying_power")
    @classmethod
    def exact_decimal(cls, value):
        return None if value is None else decimal_string(decimal_value(value))

    @field_validator("raw_broker_buying_power")
    @classmethod
    def raw_fields(cls, value):
        require(0 < len(value) <= 100, "BP_SEMANTICS_UNKNOWN", "Native buying-power evidence is required.")
        return {key: decimal_string(decimal_value(amount)) for key, amount in value.items()}

    @model_validator(mode="after")
    def validate_evidence(self):
        require(utc_datetime(self.as_of) <= utc_datetime(self.received_at), "TIME_INVALID", "Account observation cannot precede broker time.")
        if self.result_source == 'ALPACA_TRADE_UPDATES':
            require(self.execution_target.broker == 'ALPACA' and
                    not any((self.positions_complete, self.orders_complete, self.executions_complete,
                             self.lifecycle_complete, self.fees_complete)), 'ACCOUNT_SOURCE_IDENTITY_MISMATCH',
                    'Alpaca trading updates are a partial observation of the verified account.')
        if self.recovery_context is not None:
            from .connection_recovery import check_recovery_targets
            check_recovery_targets(self.execution_target, self.recovery_context)
        if self.stock_inventory is not None:
            require(all(item.instrument_id.startswith(self.execution_target.broker + ':') for item in self.stock_inventory.positions)
                and self.stock_inventory.provider_id in {None, self.execution_target.broker}
                and utc_datetime(self.stock_inventory.received_at)<=utc_datetime(self.received_at),
                'STOCK_INVENTORY_INVALID','Stock inventory must come from the same broker and enclosing observation.')
        ids = [p.contract.contract_id for p in self.positions]
        require(len(set(ids)) == len(ids), "POSITION_IDENTITY_CONFLICT", "Account positions must be net facts per complete contract.")
        for position in self.positions:
            require(utc_datetime(position.received_at) <= utc_datetime(self.received_at), "TIME_INVALID", "Position is newer than its enclosing observation.")
        require(self.bp_semantics != "UNKNOWN" or self.option_buying_power is None,
                "BP_SEMANTICS_UNKNOWN", "Do not infer option buying power from unknown native fields.")
        require(set(self.unowned_order_refs) <= set(self.open_order_refs), "ORDER_EVIDENCE_INVALID", "Unowned orders must reference observed open orders.")
        require(len({fee.fee_key for fee in self.fees}) == len(self.fees), "FEE_EVIDENCE_INVALID", "Duplicate native fee activity.")
        require(not self.fees_complete or not self.fee_quality_reasons,
                "FEE_EVIDENCE_INVALID", "Unresolved fees cannot claim source completeness.")
        require(len({item.activity_id for item in self.cash_executions}) == len(self.cash_executions),
                "EXPOSURE_FILLS_INVALID", "Account cash activities must be unique.")
        for item in self.cash_executions:
            require(item.instrument_id.startswith(self.execution_target.broker + ":") and item.provider_id in {None, self.execution_target.broker}
                    and utc_datetime(item.effective_at) <= utc_datetime(self.as_of),
                    "EXPOSURE_FILLS_INVALID", "Account funds must follow the same broker's booked execution.")
        return self


class PositionDifference(EvidenceModel):
    contract_id: Identifier
    broker_signed_contracts: Quantity | None
    owned_signed_contracts: Quantity
    unallocated_signed_contracts: Quantity | None
    owned_lot_refs: list[Identifier]
    blocking_reasons: list[str]


class AccountReconciliationEvidence(EvidenceModel):
    observation: BrokerAccountObservation
    ownership: OrdersOwnershipEvidence
    checkpoint: Hash
    complete: bool
    position_diffs: list[PositionDifference]
    unallocated_lifecycle: list[Hash]
    unowned_order_refs: list[Identifier]
    blocking_reasons: list[str]


def broker_permission_reason(reason: str) -> bool:
    """Broker eligibility metadata is advisory; native order submission decides."""
    return reason.startswith(('OPTIONS_APPROVAL_', 'TRADING_ENTITLEMENT_', 'ACCOUNT_PERMISSION_')) or reason in {
        'IB_ACCOUNT_NOT_READY', 'IB_CONNECTION_READ_ONLY',
    }


def account_readiness_reasons(observation: BrokerAccountObservation, ownership: OrdersOwnershipEvidence,
                              capabilities: OptionAccountCapabilities, now: datetime) -> set[str]:
    """Financial evidence freshness reasons shared by Account and consumers.

    This complements inventory reconciliation. Historical lineage reasons can
    require additional Account-owned records and must not be removed here.
    """
    require(now.tzinfo is not None, "TIME_INVALID", "Account clock must be timezone aware.")
    require(observation.execution_target == ownership.execution_target == capabilities.execution_target,
            "EXECUTION_TARGET_CHANGED", "Account evidence sources disagree on context.")
    require(all(utc_datetime(value) <= now for value in
                (observation.received_at, ownership.as_of, capabilities.snapshot_at)),
            "TIME_INVALID", "Account evidence is in the future.")
    reasons = {reason for reason in capabilities.readiness_reasons
        if not broker_permission_reason(reason)} - set(capabilities.advisory_reasons or [])
    if (now - utc_datetime(observation.as_of)).total_seconds() > 5:
        reasons.add("ACCOUNT_SNAPSHOT_STALE")
    if (not observation.uses_broker_callbacks
            and any((now - utc_datetime(p.broker_as_of)).total_seconds() > 5 for p in observation.positions)):
        reasons.add("POSITION_SNAPSHOT_STALE")
    if (now - utc_datetime(ownership.as_of)).total_seconds() > 5:
        reasons.add("OWNERSHIP_STALE")
    if now >= utc_datetime(capabilities.valid_until):
        reasons.add("ACCOUNT_CAPABILITIES_EXPIRED")
    if capabilities.bp_semantics != observation.bp_semantics:
        reasons.add("BP_SEMANTICS_MISMATCH")
    return reasons


def project_account_evidence(observation: BrokerAccountObservation, ownership: OrdersOwnershipEvidence,
                             *, _financial_archive=False) -> AccountReconciliationEvidence:
    if not observation.uses_broker_callbacks:
        return reconcile_account(observation, ownership, _financial_archive=_financial_archive)
    require(observation.execution_target == ownership.execution_target, "EXECUTION_TARGET_CHANGED",
            "Broker and Orders evidence scopes must match exactly.")
    reasons = set(ownership.quality_reasons)
    if not _financial_archive:
        reasons.update(set(observation.quality_reasons) - set(observation.advisory_quality_reasons or []))
    if not observation.positions_complete:
        reasons.add("POSITIONS_INCOMPLETE")
    if not ownership.complete:
        reasons.add("OWNERSHIP_INCOMPLETE")
    if ownership.unresolved_order_refs:
        reasons.add("UNRESOLVED_ORDERS")
    if observation.unresolved_positions:
        reasons.add("UNRESOLVED_POSITION_IDENTITY")
    if observation.bp_semantics == "UNKNOWN" or observation.option_buying_power is None:
        reasons.add("BP_SEMANTICS_UNKNOWN")
    lifecycle = sorted({item.revision_ref for item in observation.lifecycle_events
                        if item.revision_ref not in ownership.allocated_lifecycle_refs})
    if lifecycle:
        reasons.add("UNALLOCATED_LIFECYCLE")
    unowned = sorted(observation.unowned_order_refs)
    if unowned:
        reasons.add("UNOWNED_ORDERS")
    return AccountReconciliationEvidence(observation=observation, ownership=ownership,
        checkpoint=digest({"broker": observation.model_dump(mode="json"), "orders": ownership.model_dump(mode="json")}),
        complete=not reasons, position_diffs=[], unallocated_lifecycle=lifecycle,
        unowned_order_refs=unowned, blocking_reasons=sorted(reasons))


def reconcile_account(observation: BrokerAccountObservation, ownership: OrdersOwnershipEvidence, *, _financial_archive=False) -> AccountReconciliationEvidence:
    require(observation.execution_target == ownership.execution_target, "EXECUTION_TARGET_CHANGED", "Broker and Orders evidence scopes must match exactly.")
    broker = {p.contract.contract_id: p for p in observation.positions}
    lots: dict[str, list[OwnedLotEvidence]] = {}
    for lot in ownership.lots:
        lots.setdefault(lot.contract_id, []).append(lot)
    # Broker carrying-cost metadata is display information. Unknown units do
    # not invalidate reconciled quantities or prevent a reduce-only exit.
    # Closed financial archives retain opaque provider quality notes instead
    # of reclassifying them with today's admission policy. All structural
    # completeness, positions, ownership and lifecycle checks below still run;
    # the source checksum includes the original, unchanged quality notes.
    reasons = set() if _financial_archive else set(observation.quality_reasons) - set(observation.advisory_quality_reasons or [])
    reasons.update(ownership.quality_reasons)
    for complete, reason in ((observation.positions_complete, "POSITIONS_INCOMPLETE"),
                            (observation.orders_complete, "ORDERS_INCOMPLETE"),
                            (observation.executions_complete, "EXECUTIONS_INCOMPLETE"),
                            (observation.lifecycle_complete, "LIFECYCLE_INCOMPLETE"),
                            (ownership.complete, "OWNERSHIP_INCOMPLETE")):
        if not complete:
            # TWS exposes a bounded execution window; Flex supplies historical
            # lifecycle reports later. Neither is full history. Current IB
            # trading relies on the durable Orders ledger and exact broker
            # positions/open orders below, including unresolved orders and
            # every observed unallocated lifecycle event.
            if reason in {"EXECUTIONS_INCOMPLETE", "LIFECYCLE_INCOMPLETE"}:
                continue
            reasons.add(reason)
    if observation.bp_semantics == "UNKNOWN" or observation.option_buying_power is None:
        reasons.add("BP_SEMANTICS_UNKNOWN")
    unowned_orders = sorted(set(observation.unowned_order_refs) | (set(observation.open_order_refs) - set(ownership.owned_order_refs)))
    if unowned_orders:
        reasons.add("UNOWNED_ORDERS")
    if observation.unresolved_positions:
        reasons.add("UNRESOLVED_POSITION_IDENTITY")
    if ownership.unresolved_order_refs:
        reasons.add("UNRESOLVED_ORDERS")
    diffs = []
    for contract_id in sorted(broker.keys() | lots.keys()):
        position, owned = broker.get(contract_id), lots.get(contract_id, [])
        broker_qty = position.signed_contracts if position else (0 if observation.positions_complete else None)
        owned_qty = sum(lot.signed_remaining_contracts for lot in owned)
        difference = None if broker_qty is None else broker_qty - owned_qty
        blocking = []
        if difference is None:
            blocking.append("BROKER_QUANTITY_UNKNOWN")
        elif difference != 0:
            blocking.append("UNALLOCATED_POSITION")
        signs = {1 if lot.signed_remaining_contracts > 0 else -1 for lot in owned if lot.signed_remaining_contracts}
        if len(signs) > 1:
            blocking.append("OPPOSING_OWNED_LOTS")
        if position and position.cost_basis_unit == "UNKNOWN" and observation.position_cost_required:
            blocking.append("COST_BASIS_UNIT_UNKNOWN")
        reasons.update(blocking)
        diffs.append(PositionDifference(contract_id=contract_id, broker_signed_contracts=broker_qty,
            owned_signed_contracts=owned_qty, unallocated_signed_contracts=difference,
            owned_lot_refs=sorted(lot.lot_id for lot in owned), blocking_reasons=blocking))
    latest, revisions = {}, {}
    for event in observation.lifecycle_events:
        key = (event.source, event.activity_id)
        revision_key = (*key, event.revision)
        require(revisions.setdefault(revision_key, event.model_dump(mode="json")) == event.model_dump(mode="json"),
                "LIFECYCLE_REVISION_CONFLICT", "Same lifecycle revision has conflicting contents.")
        previous = latest.get(key)
        if previous is None or event.revision > previous.revision:
            latest[key] = event
    unallocated = sorted(event.revision_ref for event in latest.values() if event.revision_ref not in ownership.allocated_lifecycle_refs)
    if unallocated:
        reasons.add("UNALLOCATED_LIFECYCLE")
    evidence_hash = digest({"broker": observation.model_dump(mode="json"), "orders": ownership.model_dump(mode="json")})
    return AccountReconciliationEvidence(observation=observation, ownership=ownership, checkpoint=evidence_hash,
        complete=not reasons, position_diffs=diffs, unallocated_lifecycle=unallocated,
        unowned_order_refs=unowned_orders, blocking_reasons=sorted(reasons))


def normalize_position_cost(raw: str | None, *, unit: str, signed_contracts: int, multiplier: int) -> tuple[str | None, str | None]:
    """Return signed total carrying cost and exact premium; unknown stays unknown.

    Adapters must explicitly declare a documented source unit. CASH_TOTAL is
    already signed; per-contract/per-unit average costs are positive prices.
    A repeating average is omitted, never rounded into authoritative evidence.
    """
    require(type(signed_contracts) is int and type(multiplier) is int and multiplier > 0,
            "COST_BASIS_INVALID", "Cost normalization requires explicit quantity and multiplier.")
    require(unit in {"CASH_TOTAL", "CASH_PER_CONTRACT", "PREMIUM_PER_UNIT", "UNKNOWN"}, "COST_BASIS_UNIT_UNKNOWN", "Unsupported cost unit.")
    if raw is None or unit == "UNKNOWN":
        return None, None
    value = decimal_value(raw)
    with localcontext() as ctx:
        ctx.prec = 160
        if unit != "CASH_TOTAL":
            require(value >= 0, "COST_BASIS_INVALID", "Per-unit average cost must be nonnegative.")
        total = value if unit == "CASH_TOTAL" else value * signed_contracts * (multiplier if unit == "PREMIUM_PER_UNIT" else 1)
        total_text = decimal_string(total)
        if not signed_contracts:
            require(total == 0, "COST_BASIS_INVALID", "A flat position cannot retain carrying cost.")
            return total_text, None
        denominator = Decimal(signed_contracts * multiplier)
        premium = total / denominator
        require(premium >= 0, "COST_BASIS_INVALID", "Signed cost must follow position direction.")
        # Test divisibility at protocol precision without rounding the total.
        units = (total * Decimal(10**12)) / denominator
        if units != units.to_integral_value():
            return total_text, None
        return total_text, decimal_string(premium)
