"""Private, exact Orders/Risk/Runner contracts for admitted cash stock orders."""

from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator, model_serializer

from algo_trader_broker_sdk import OrderResult, StockOrderRequest, dataclass_to_payload
from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import canonical_bytes, decimal_string, decimal_value, digest, utc_datetime
from .errors import require
from .models import ExecutionTarget

Version = Annotated[int, Field(ge=1, le=2**53 - 1)]


def exact_wire(value):
    if isinstance(value, (float, Decimal)):
        return decimal_string(Decimal(str(value)))
    if isinstance(value, dict): return {key: exact_wire(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)): return [exact_wire(item) for item in value]
    return value


def broker_number(value):
    result = float(decimal_value(value))
    require(Decimal(str(result)) == decimal_value(value), "BROKER_AMOUNT_PRECISION_UNSUPPORTED",
            "The legacy native DTO cannot represent this exact decimal.")
    return result


class StockDispatchPayload(EvidenceModel):
    symbol: Identifier
    side: Literal["BUY", "SELL"]
    quantity: str
    order_type: Literal["LMT"]
    limit_price: str
    stop_price: None = None
    exchange: Identifier = "SMART"
    currency: Literal["USD"] = "USD"
    primary_exchange: Identifier | None = None
    local_symbol: Identifier | None = None
    trading_class: Identifier | None = None
    contract_id: Version | None = None
    tif: Literal["DAY", "GTC"] = "DAY"
    client_order_id: Identifier
    outside_rth: bool | None = None
    position_effect: Literal["OPEN", "CLOSE"] | None = None
    adapter_order_id: None = None
    adapter_parameters: dict = Field(default_factory=dict)

    @field_validator("quantity", "limit_price")
    @classmethod
    def positive(cls, value):
        require(decimal_value(value) > 0, "DISPATCH_REQUEST_INVALID", "Cash limit quantity and price must be positive.")
        broker_number(value)
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def runtime_parameters(self):
        require((self.side == "BUY" and self.position_effect in {None, "OPEN", "CLOSE"}) or
                (self.side == "SELL" and self.position_effect == "CLOSE"),
                "DISPATCH_REQUEST_INVALID", "Cash sells require an explicit owned close.")
        canonical_bytes(self.adapter_parameters)
        early_fields = {"includeEarly", "conditionsIncludeEarly"}
        require(set(self.adapter_parameters) <= {"executionContext", "executionRequestTimeoutSeconds"} | early_fields,
                "DISPATCH_REQUEST_INVALID", "Guarded stock requests do not accept arbitrary adapter overrides.")
        require(all(type(self.adapter_parameters[name]) is bool
                    for name in early_fields & self.adapter_parameters.keys()),
                "DISPATCH_REQUEST_INVALID", "IB EARLY order fields require explicit Booleans.")
        return self

    @classmethod
    def from_broker(cls, request, target):
        require(type(request) is StockOrderRequest and request.account in {None, "", target.account_id},
                "EXECUTION_TARGET_CHANGED", "Expected a stock request for the admitted stable account.")
        payload = exact_wire(asdict(request))
        payload.pop("account")
        for key in ("quantity", "limit_price"):
            if type(payload[key]) is int: payload[key] = str(payload[key])
        return cls.model_validate(payload)

    def to_broker(self, target):
        payload = self.model_dump(mode="json")
        payload["quantity"], payload["limit_price"] = broker_number(self.quantity), broker_number(self.limit_price)
        return StockOrderRequest(account=target.account_id, **payload)


class ExposureSendIntent(EvidenceModel):
    context: ExecutionTarget
    order_id: Version
    command_id: Identifier
    reservation_id: Identifier
    reservation_version: Version
    order_payload_hash: Hash
    claim_hash: Hash
    account_checkpoint: Hash
    expires_at: str

    @field_validator("expires_at")
    @classmethod
    def time(cls, value):
        utc_datetime(value)
        return value


class StockDispatchCommand(EvidenceModel):
    intent: ExposureSendIntent
    stock: StockDispatchPayload
    expected_adapter_id: Identifier | None = None

    @model_serializer(mode="wrap")
    def retain_legacy_wire(self, handler):
        payload = handler(self)
        if self.expected_adapter_id is None:
            payload.pop("expected_adapter_id", None)
        return payload

    @property
    def context(self): return self.intent.context

    @property
    def request_hash(self): return digest(self.model_dump(mode="json"))


class DispatchAuthorization(EvidenceModel):
    authority: Literal["ORDERS", "RISK"]
    request_hash: Hash
    checked_at: str
    valid_until: str

    @model_validator(mode="after")
    def validity(self):
        span = (utc_datetime(self.valid_until) - utc_datetime(self.checked_at)).total_seconds()
        require(0 < span <= 2, "DISPATCH_AUTHORIZATION_INVALID", "Dispatch authorization lasts at most two seconds.")
        return self

    def check(self, request, authority, now: datetime):
        require(self.authority == authority and self.request_hash == request.request_hash,
                "DISPATCH_AUTHORIZATION_INVALID", "Authority returned another dispatch proof.")
        require(utc_datetime(self.checked_at) <= now < utc_datetime(self.valid_until) <= utc_datetime(request.intent.expires_at),
                "DISPATCH_AUTHORIZATION_EXPIRED", f"{authority} authority is not current: checked={self.checked_at}, "
                f"now={now.isoformat()}, until={self.valid_until}, intent_until={request.intent.expires_at}.")


class StockDispatchReceipt(EvidenceModel):
    request_hash: Hash
    adapter_id: Identifier
    adapter_order_id: Identifier
    adapter_order_ref: Identifier | None
    status: Identifier
    filled: str
    remaining: str
    avg_fill_price: str | None
    contract: dict
    adapter_metadata: dict

    @field_validator("filled", "remaining", "avg_fill_price")
    @classmethod
    def amounts(cls, value):
        if value is None: return value
        require(decimal_value(value) >= 0, "DISPATCH_RECEIPT_INVALID", "A stock receipt cannot have negative quantities or prices.")
        broker_number(value)
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def json(self):
        canonical_bytes(self.contract)
        canonical_bytes(self.adapter_metadata)
        return self

    @classmethod
    def from_broker(cls, command, result):
        require(type(result) is OrderResult, "DISPATCH_RECEIPT_INVALID", "Native submission returned no order acknowledgement.")
        payload = exact_wire(dataclass_to_payload(result))
        for key in ("filled", "remaining", "avg_fill_price"):
            if type(payload[key]) is int: payload[key] = str(payload[key])
        return cls(request_hash=command.request_hash, **payload)

    def to_broker(self):
        payload = self.model_dump(mode="json", exclude={"request_hash"})
        for key in ("filled", "remaining", "avg_fill_price"):
            if payload[key] is not None: payload[key] = broker_number(payload[key])
        return OrderResult(**payload)
