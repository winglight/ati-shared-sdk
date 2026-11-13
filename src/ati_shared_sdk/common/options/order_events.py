"""Private broker-fact envelopes and conservative order-state projection.

Raw bytes must be retained before constructing these normalized facts. These
objects do not grant submission authority or prove reconciliation completeness.
Native session keys come from the broker adapter, never a reconnect generation.
"""

from dataclasses import dataclass
from typing import Annotated, Literal, Mapping

from pydantic import Field, TypeAdapter, field_validator, model_validator, model_serializer

from .account_evidence import EvidenceModel, account_key
from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .errors import require


Reference = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^\S(?:[\s\S]*\S)?$")]
ContractId = Annotated[str, Field(pattern=r"^opt_[0-9a-f]{64}$")]
Positive = Annotated[int, Field(ge=1, le=2**53 - 1)]
BrokerStatus = Literal["ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELED", "REJECTED", "EXPIRED"]


def client_order_reference(target, group_id: str) -> str:
    require(type(group_id) is str and 0 < len(group_id) <= 128 and group_id == group_id.strip(),
            "GROUP_ID_INVALID", "An exact group ID is required.")
    return "atiopt_" + digest([account_key(target), group_id])[:40]


def native_order_reference(target, session_key: str, native_id: str) -> str:
    """Account evidence reference; native IDs are never detached from their session.

    Account adapters must supply the same reference for an observed open order.
    A client reference alone does not prove that a broker accepted that order.
    """
    correlation = BrokerCorrelation(client_order_ref=None, broker_order_id=native_id,
                                    broker_order_session_key=session_key)
    return "order_" + digest([account_key(target), correlation.broker_order_session_key, correlation.broker_order_id])


class BrokerCorrelation(EvidenceModel):
    client_order_ref: Annotated[str, Field(min_length=1, max_length=48)] | None
    broker_order_id: Reference | None
    broker_order_session_key: Reference | None

    @model_validator(mode="after")
    def exact_references(self):
        require(self.client_order_ref is None or self.client_order_ref == self.client_order_ref.strip(),
                "BROKER_CORRELATION_REQUIRED", "Client references cannot contain surrounding whitespace.")
        require((self.broker_order_id is None) == (self.broker_order_session_key is None),
                "BROKER_SESSION_REQUIRED", "A native order ID requires its exact native session namespace.")
        require(self.client_order_ref is not None or self.broker_order_id is not None,
                "BROKER_CORRELATION_REQUIRED", "An exact client or native order reference is required.")
        return self


class NativeExecutionOrigin(EvidenceModel):
    source: Reference
    order_id: Reference
    native_contract_id: Reference
    local_symbol: Reference
    provider_id: Reference | None = None
    order_namespace: Reference | None = None
    match_candidate: Reference | None = None

    @model_serializer(mode="wrap")
    def legacy_wire(self, handler):
        payload = handler(self)
        for name in ("provider_id","order_namespace","match_candidate"):
            if getattr(self,name) is None:
                payload.pop(name,None)
        return payload


class LegExecutionFact(EvidenceModel):
    kind: Literal["EXECUTION"]
    correlation: BrokerCorrelation
    broker_execution_id: Reference
    contract_id: ContractId
    leg_id: Reference | None
    revision: Positive
    side: Literal["BUY", "SELL"]
    contracts: Positive | None
    price: str | None
    multiplier: Positive
    effective_at: str
    is_bust: bool
    native_evidence: NativeExecutionOrigin | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        wire = handler(self)
        if self.native_evidence is None: wire.pop("native_evidence", None)
        return wire

    @field_validator("price")
    @classmethod
    def exact_price(cls, value):
        if value is None:
            return None
        price = decimal_value(value)
        require(price >= 0, "PRICE_INVALID", "Executed premium cannot be negative.")
        return decimal_string(price)

    @model_validator(mode="after")
    def execution_evidence(self):
        utc_datetime(self.effective_at)
        require((self.contracts is None) == (self.price is None) and (self.is_bust or self.contracts is not None),
                "EXECUTION_EVIDENCE_REQUIRED", "A fill needs quantity and premium; a bust may reference prior execution evidence.")
        require(self.native_evidence is None or (self.revision == 1 and not self.is_bust and
            self.correlation.broker_order_id == self.native_evidence.order_id and
            (self.native_evidence.order_namespace is None or self.correlation.broker_order_session_key == self.native_evidence.order_namespace)),
            "EXECUTION_ALIAS_INVALID", "Original execution evidence requires its declared order namespace and first revision.")
        return self


class LegFeeFact(EvidenceModel):
    kind: Literal["FEE"]
    correlation: BrokerCorrelation
    broker_execution_id: Reference
    contract_id: ContractId
    leg_id: Reference | None
    revision: Positive
    fee_cash: str
    currency: Literal["USD"]
    status: Literal["PROVISIONAL", "FINAL"]
    effective_at: str

    @field_validator("fee_cash")
    @classmethod
    def exact_fee(cls, value):
        return decimal_string(decimal_value(value))

    @field_validator("effective_at")
    @classmethod
    def exact_time(cls, value):
        utc_datetime(value)
        return value


class BrokerOrderStatusFact(EvidenceModel):
    kind: Literal["STATUS"]
    correlation: BrokerCorrelation
    status: BrokerStatus
    effective_at: str

    @field_validator("effective_at")
    @classmethod
    def exact_time(cls, value):
        utc_datetime(value)
        return value


class BrokerOrderLinkFact(EvidenceModel):
    kind: Literal["LINK"]
    correlation: BrokerCorrelation
    leg_id: Reference | None

    @model_validator(mode="after")
    def complete_link(self):
        require(self.correlation.client_order_ref is not None and self.correlation.broker_order_id is not None,
                "BROKER_LINK_EVIDENCE_REQUIRED", "A link requires both durable client and native references.")
        return self


class BrokerLegLinkFact(EvidenceModel):
    kind: Literal["LEG_LINK"]
    correlation: BrokerCorrelation
    contract_id: ContractId

    @model_validator(mode="after")
    def complete_link(self):
        require(self.correlation.client_order_ref is not None and self.correlation.broker_order_id is not None,
                "BROKER_LINK_EVIDENCE_REQUIRED", "A child link requires parent client and native child references.")
        return self


class BrokerLegStatusFact(BrokerOrderStatusFact):
    kind: Literal["LEG_STATUS"]
    contract_id: ContractId


AtomicBrokerFact = Annotated[LegExecutionFact | LegFeeFact | BrokerOrderStatusFact | BrokerOrderLinkFact | BrokerLegLinkFact | BrokerLegStatusFact,
                            Field(discriminator="kind")]


class BrokerFactBatch(EvidenceModel):
    """One immutable interpretation of one native frame, applied atomically."""
    kind: Literal["BATCH"]
    facts: list[AtomicBrokerFact] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def bounded_frame(self):
        require(sum(fact.kind == "STATUS" for fact in self.facts) <= 1,
                "BROKER_BATCH_INVALID", "A frame may carry at most one parent status.")
        hashes = [digest(fact.model_dump(mode="json")) for fact in self.facts]
        require(len(hashes) == len(set(hashes)), "BROKER_BATCH_INVALID", "Duplicate components in one native frame.")
        return self


BrokerFact = Annotated[LegExecutionFact | LegFeeFact | BrokerOrderStatusFact | BrokerOrderLinkFact | BrokerLegLinkFact | BrokerLegStatusFact | BrokerFactBatch,
                      Field(discriminator="kind")]
BROKER_FACT = TypeAdapter(BrokerFact)


@dataclass(frozen=True)
class GroupProgress:
    status: str
    reasons: frozenset[str]


def project_group_progress(current_status: str, targets: Mapping[str, int], actual: Mapping[str, int],
                           broker_statuses: set[str]) -> GroupProgress:
    """Native status is nonfinancial evidence, irrespective of arrival order.

    Terminal observations never release lots or the close slot. A completed
    exact leg allocation can settle a cancel/fill race; other contradictory
    terminal facts require reconciliation. Corrections may reduce actual fills.
    """
    require(bool(targets) and set(actual) <= set(targets) and all(type(n) is int and n > 0 for n in targets.values()) and
            all(type(n) is int and n >= 0 for n in actual.values()), "GROUP_QUANTITY_INVALID", "Progress requires exact leg quantities.")
    require(broker_statuses <= {"ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELED", "REJECTED", "EXPIRED"},
            "BROKER_STATUS_INVALID", "Unknown native state cannot become group authority.")
    reasons = set()
    complete = all(actual.get(leg, 0) >= qty for leg, qty in targets.items())
    partial = any(actual.values())
    terminals = broker_statuses & {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
    # Cancellation can race execution. Both native observations are terminal,
    # and the independent financial ledger proves the entire exact allocation.
    # Preserve both original status facts without turning this expected race
    # into permanently incomplete ownership that prevents reducing those lots.
    # A bust, missing leg or overfill immediately removes this narrow exception.
    settled_cancel_fill = (terminals == {"FILLED", "CANCELED"}
        and all(actual.get(leg, 0) == qty for leg, qty in targets.items()))
    if len(terminals) > 1 and not settled_cancel_fill:
        reasons.add("BROKER_TERMINAL_CONFLICT")
    if any(actual.get(leg, 0) > qty for leg, qty in targets.items()):
        reasons.add("ORDER_OVERFILLED")
    if "FILLED" in broker_statuses and not complete:
        reasons.add("ALLOCATION_PENDING")
    if "PARTIALLY_FILLED" in broker_statuses and not partial:
        reasons.add("ALLOCATION_PENDING")
    if complete:
        status = "FILLED"
    elif len(terminals - {"FILLED"}) == 1:
        status = next(iter(terminals - {"FILLED"}))
    elif len(terminals - {"FILLED"}) > 1:
        status = "SUBMISSION_UNKNOWN"
    elif "CANCEL_PENDING" in broker_statuses or current_status == "CANCEL_PENDING":
        status = "CANCEL_PENDING"
    elif partial:
        status = "PARTIALLY_FILLED"
    elif broker_statuses or current_status in {"FILLED", "PARTIALLY_FILLED"}:
        status = "ACKNOWLEDGED"
    else:
        status = current_status
    return GroupProgress(status, frozenset(reasons))
