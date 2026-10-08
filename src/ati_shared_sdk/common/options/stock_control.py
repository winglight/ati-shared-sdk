"""Control and retained native evidence for a previously admitted stock order."""

from datetime import timedelta
from decimal import Decimal, localcontext

from pydantic import Field, model_validator

from algo_trader_broker_sdk.cash_control import CashOrderQuery, CashOrderState
from algo_trader_broker_sdk.options import option_from_payload

from .account_evidence import EvidenceModel, Hash, Identifier, account_key
from .canonical import decimal_value, digest, utc_datetime
from .errors import require
from .guarded_dispatch import StockDispatchCommand
from .models import ExecutionTarget


class StockControlCommand(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    original: StockDispatchCommand
    instrument_id: Identifier
    broker_order_id: Identifier | None
    expires_at: str

    @model_validator(mode="after")
    def original_scope(self):
        require(account_key(self.context) == account_key(self.original.context)
                and self.instrument_id.startswith(self.context.broker + ":"),
                "EXECUTION_TARGET_CHANGED", "Stock control must retain the original financial account and instrument.")
        utc_datetime(self.expires_at)
        return self

    @property
    def request_hash(self):
        return digest(self.model_dump(mode="json"))

    def native_query(self):
        stock, target = self.original.stock, self.context
        return CashOrderQuery("options/1.0", account_key(target), target.profile_id, target.expected_generation,
            target.account_id, target.environment.lower(), stock.client_order_id, self.broker_order_id,
            self.instrument_id, stock.symbol, stock.side, stock.quantity, stock.limit_price, stock.tif)


class StockControlAuthorization(EvidenceModel):
    request_hash: Hash
    checked_at: str
    valid_until: str

    def check(self, command, now):
        require(self.request_hash == command.request_hash, "CONTENT_HASH_CONFLICT", "Cancel authority changed its original order.")
        start, end = utc_datetime(self.checked_at), utc_datetime(self.valid_until)
        require(start <= now < end <= min(start + timedelta(seconds=2), utc_datetime(command.expires_at)),
                "DISPATCH_AUTHORIZATION_EXPIRED", "Cash cancellation requires current Orders authority.")


class StockControlEvidence(EvidenceModel):
    command: StockControlCommand
    native: dict
    recorded_at: str

    @model_validator(mode="after")
    def native_scope(self):
        state = option_from_payload(CashOrderState, self.native)
        require(state.query == self.command.native_query(), "EXECUTION_TARGET_CHANGED", "Native cash evidence changed its query.")
        require(utc_datetime(state.observed_at) <= utc_datetime(self.recorded_at), "TIME_INVALID", "Evidence cannot precede its observation.")
        return self

    @property
    def state(self):
        return option_from_payload(CashOrderState, self.native)

    @property
    def evidence_hash(self):
        return digest(self.model_dump(mode="json"))

    def require_zero_terminal(self):
        require(self.state.status in {"CANCELLED", "EXPIRED", "REJECTED"} and self.state.filled_quantity is not None
                and decimal_value(self.state.filled_quantity) == 0,
                "EXPOSURE_UNRESOLVED", "Only a native terminal order with explicit zero cumulative fills proves no exposure.")
        return self


class StockTerminalQuery(EvidenceModel):
    context: ExecutionTarget
    order_id: int = Field(ge=1, le=2**53 - 1)
    reservation_id: Identifier
    evidence_ref: Hash


class StockTerminalEvidence(EvidenceModel):
    query: StockTerminalQuery
    native_evidence: StockControlEvidence
    order_payload_hash: Hash
    checked_at: str

    @model_validator(mode="after")
    def original_order(self):
        command = self.native_evidence.command
        require(command.context == self.query.context and command.original.intent.order_id == self.query.order_id
                and command.original.intent.reservation_id == self.query.reservation_id
                and command.original.intent.order_payload_hash == self.order_payload_hash
                and self.native_evidence.evidence_hash == self.query.evidence_ref,
                "EXPOSURE_TERMINAL_INVALID", "Terminal proof must retain its order, reservation and payload.")
        self.native_evidence.require_zero_terminal()
        utc_datetime(self.checked_at)
        return self


class StockExecutionEvidence(EvidenceModel):
    fill_id: int = Field(ge=1)
    broker_execution_id: Identifier
    quantity: str
    price: str
    currency: str

    @model_validator(mode="after")
    def exact_execution(self):
        quantity = decimal_value(self.quantity)
        require(quantity > 0 and quantity == quantity.to_integral_value() and
                decimal_value(self.price) >= 0 and self.currency == "USD",
                "EXPOSURE_FILLS_INVALID", "Cash reflection requires actual whole-share USD executions.")
        return self


class StockReflectionEvidence(EvidenceModel):
    query: StockTerminalQuery
    native_evidence: StockControlEvidence
    order_payload_hash: Hash
    fills: list[StockExecutionEvidence] = Field(min_length=1, max_length=10000)
    checked_at: str

    def require_account_executions(self, observation):
        state = self.native_evidence.state
        booked = [item for item in observation.cash_executions if item.broker_order_id == state.broker_order_id]
        require(len(booked) == len(self.fills), "ACCOUNT_EXECUTIONS_UNREFLECTED",
                "Every local fill needs an independent booked Account activity.")
        matched = set()
        for fill in self.fills:
            candidates = [item for item in booked if fill.broker_execution_id in {item.activity_id, item.execution_id}
                and item.instrument_id == state.query.instrument_id and item.symbol == state.query.symbol
                and item.side == state.query.side and item.currency == fill.currency
                and decimal_value(item.quantity) == decimal_value(fill.quantity)
                and decimal_value(item.price) == decimal_value(fill.price)]
            require(len(candidates) == 1 and candidates[0].activity_id not in matched,
                    "ACCOUNT_EXECUTIONS_UNREFLECTED", "Account activity must match the exact native order, asset and execution economics.")
            matched.add(candidates[0].activity_id)

    @model_validator(mode="after")
    def filled_order(self):
        command, state = self.native_evidence.command, self.native_evidence.state
        require(command.context == self.query.context and command.original.intent.order_id == self.query.order_id
                and command.original.intent.reservation_id == self.query.reservation_id
                and command.original.intent.order_payload_hash == self.order_payload_hash,
                "EXPOSURE_TERMINAL_INVALID", "Reflection must retain its order, reservation and payload.")
        require(state.status in {"FILLED", "CANCELLED", "EXPIRED", "REJECTED"} and state.filled_quantity is not None,
                "EXPOSURE_UNRESOLVED", "Reflection requires an explicit native terminal quantity.")
        require(len({item.fill_id for item in self.fills}) == len(self.fills) and
                len({item.broker_execution_id for item in self.fills}) == len(self.fills),
                "EXPOSURE_FILLS_INVALID", "Executions cannot be counted twice.")
        with localcontext() as context:
            context.prec = 160
            filled = sum((decimal_value(item.quantity) for item in self.fills), Decimal(0))
        require(0 < filled == decimal_value(state.filled_quantity) <= decimal_value(state.query.quantity),
                "EXPOSURE_FILLS_INCOMPLETE", "Local executions must exactly match native terminal fills.")
        require(self.query.evidence_ref == digest(dict(native=self.native_evidence.model_dump(mode="json"),
                    fills=[item.model_dump(mode="json") for item in self.fills])),
                "CONTENT_HASH_CONFLICT", "Reflection proof changed its native observation or executions.")
        utc_datetime(self.checked_at)
        return self
