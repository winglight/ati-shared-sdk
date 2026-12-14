"""Private Guardian control envelopes; callers cannot supply positions or leases."""

from typing import Literal
from urllib.parse import quote

from pydantic import Field, field_validator, model_validator, model_serializer
from decimal import Decimal, localcontext

from .account_evidence import EvidenceModel, Hash, Identifier, OrdersOwnershipEvidence, Quantity, account_key
from .account_client import AccountEvidenceSnapshot
from .cancel import OptionUnsentCancellation
from .reprice import OptionReplaceRequest
from .recovery import OptionRecovery
from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .contract import content_hash
from .economics import liquidation_has_depth, quote_value, signed_net, split_inventory
from .exit_evaluator import ExitDecision, ExitState, evaluate_exit
from .underlying_market import UnderlyingSnapshot
from .market import OptionMarketEvidence
from .schedule import within_entry_window
from .errors import OptionDomainError, require
from .models import ClosePermit, ExecutionTarget, Fill, FeeRevision, OptionExecutionSpec, OptionOrderGroupCommand, OrderGroup, ProtectionSession, OptionExitPolicy
from .orders_control import Epoch
from .service_http import OptionServiceHttpClient
from .close_authorization import ProtectionCloseAuthorization
from .entry_authorization import ProtectionEntryAuthorization
from .trail_mode import OptionTrailMode, ProtectionTrailToggle
from .profit_target_trail import ProfitTargetTrail, follow_profit_target


class ProtectionCommand(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: Epoch


class ProtectionTighten(ProtectionCommand):
    price_revision: bool = False
    rule_revision: bool = False
    exit_policy: OptionExitPolicy | None = None

    @model_serializer(mode="wrap")
    def preserve_wire(self, handler):
        wire = handler(self)
        if self.exit_policy is None: wire.pop("exit_policy", None)
        if not self.price_revision: wire.pop("price_revision", None)
        if not self.rule_revision: wire.pop("rule_revision", None)
        return wire

    new_stop_value: str
    reason: Identifier

    @field_validator("new_stop_value")
    @classmethod
    def exact_stop(cls, value):
        return decimal_string(decimal_value(value))


class ProtectionCarryApproval(ProtectionCommand):
    review_hash: Hash


class ProtectionHoldingRevision(ProtectionCommand):
    mode: Literal['INTRADAY', 'MULTI_DAY']
    expected_due_at: str
    due_at: str | None = None

    @model_validator(mode='after')
    def validate_deadlines(self):
        utc_datetime(self.expected_due_at)
        if self.due_at is not None:
            utc_datetime(self.due_at)
        return self


class ProtectionCloseRequest(ProtectionCommand):
    reason: Literal["USER", "GLOBAL_HALT", "TIME", "STOP", "ASSIGNMENT"]
    requested_groups: Epoch | None = None
    selected_leg_ids: list[Identifier] | None = Field(default=None,min_length=1,max_length=1)
    retry_selected_close: bool = False
    requested_at: str | None = None

    @field_validator('requested_at')
    @classmethod
    def request_clock(cls, value):
        if value is not None:
            utc_datetime(value)
        return value

    @model_serializer(mode='wrap')
    def preserve_previous(self, handler):
        wire=handler(self)
        if self.selected_leg_ids is None:wire.pop('selected_leg_ids',None)
        if not self.retry_selected_close:wire.pop('retry_selected_close',None)
        if self.requested_at is None:wire.pop('requested_at',None)
        return wire


class ProtectionOrdersQuery(EvidenceModel):
    context: ExecutionTarget
    protection_session_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    plan_hash: Hash


class ProtectionGroupEvidence(EvidenceModel):
    order_group: OrderGroup
    resource_version: Epoch
    active_close: bool
    progress_reasons: list[Identifier]
    dispatch_attempted: bool = False
    reprice_request: OptionReplaceRequest | None = None
    rejection_reason: str | None = Field(default=None, max_length=4096)

    @model_serializer(mode="wrap")
    def preserve_earlier_wire(self, handler):
        wire = handler(self)
        if self.rejection_reason is None:
            wire.pop('rejection_reason', None)
        if self.reprice_request is None:
            wire.pop("reprice_request", None)
        if not self.dispatch_attempted:
            wire.pop("dispatch_attempted", None)
        return wire


class ProtectionLotEvidence(EvidenceModel):
    lot_id: Identifier
    leg_id: Identifier
    contract_id: Identifier
    signed_remaining_contracts: Quantity
    reserved_close_contracts: int = Field(ge=0, le=2**53 - 1)


class ProtectionOrdersEvidence(EvidenceModel):
    query: ProtectionOrdersQuery
    ownership: OrdersOwnershipEvidence
    financial_sequence: int = Field(ge=0, le=2**53 - 1)
    raw_sequence: int = Field(ge=0, le=2**53 - 1)
    groups: list[ProtectionGroupEvidence] = Field(max_length=10000)
    lots: list[ProtectionLotEvidence] = Field(max_length=10000)
    checkpoint: Hash
    opening_fills: list[Fill] = Field(default_factory=list, max_length=10000)
    opening_fee_revisions: list[FeeRevision] = Field(default_factory=list,max_length=10000)

    @model_serializer(mode="wrap")
    def preserve_earlier_snapshot(self, handler):
        wire = handler(self)
        if not self.opening_fills:
            wire.pop("opening_fills", None)
        if not self.opening_fee_revisions:wire.pop('opening_fee_revisions',None)
        return wire

    @model_validator(mode="after")
    def check_scope(self):
        query = self.query
        require(self.ownership.execution_target == query.context, "EXECUTION_TARGET_CHANGED", "Protection ownership context differs.")
        require(len({item.order_group.order_group_id for item in self.groups}) == len(self.groups)
                and len({item.lot_id for item in self.lots}) == len(self.lots), "OWNERSHIP_CONFLICT", "Duplicate protection evidence.")
        for item in self.groups:
            group = item.order_group
            require(account_key(group.execution_target) == account_key(query.context) and
                    (group.basket_id, group.round_id, group.plan_hash, group.protection_session_id) ==
                    (query.basket_id, query.round_id, query.plan_hash, query.protection_session_id),
                    "PROTECTION_SCOPE_CONFLICT", "Orders group differs from the frozen protection scope.")
        groups = {item.order_group.order_group_id: item.order_group for item in self.groups}
        require(len({fill.fill_id for fill in self.opening_fills}) == len(self.opening_fills),
                "FILL_IDENTITY_CONFLICT", "Opening premium requires current unique fill revisions.")
        for fill in self.opening_fills:
            group = groups.get(fill.order_group_id)
            require(group is not None and group.action == "OPEN" and any(
                (leg.leg_id, leg.contract_id, leg.side) == (fill.leg_id, fill.contract_id, fill.side) for leg in group.legs),
                "FILL_IDENTITY_CONFLICT", "Opening premium fill differs from its original group.")
        require(len({fee.fill_id for fee in self.opening_fee_revisions})==len(self.opening_fee_revisions)
            and {fee.fill_id for fee in self.opening_fee_revisions}<={fill.fill_id for fill in self.opening_fills},
            'FEE_IDENTITY_CONFLICT','Protection retains one current fee revision per opening fill.')
        selected = {lot.lot_id: lot for lot in self.ownership.lots if (lot.basket_id, lot.round_id) == (query.basket_id, query.round_id)}
        require(set(selected) == {lot.lot_id for lot in self.lots} and all(
            (selected[lot.lot_id].contract_id, selected[lot.lot_id].signed_remaining_contracts) ==
            (lot.contract_id, lot.signed_remaining_contracts) for lot in self.lots),
            "OWNERSHIP_CONFLICT", "Session quantities differ from Orders financial ownership.")
        require(self.checkpoint == digest(self.model_dump(mode="json", exclude={"checkpoint"})),
                "PROTECTION_EVIDENCE_INVALID", "Protection snapshot contents changed.")
        return self


class ProtectionEvaluation(EvidenceModel):
    evaluated_at: str
    action: Literal["HOLD", "CLOSE", "REDUCE_RESIDUAL", "RECONCILE"]
    reason: str | None
    liquidation_value: str | None
    entry_signed_premium: str | None
    market_snapshot_hash: Hash | None
    orders_checkpoint: Identifier
    account_checkpoint: Identifier
    quality_reasons: list[str]
    input_mode: Literal['OWNED_FILL_OBSERVATION'] | None = None

    @model_serializer(mode='wrap')
    def preserve_current_reconciliation_wire(self, handler):
        wire = handler(self)
        if self.input_mode is None:
            wire.pop('input_mode', None)
        return wire


class ProtectionTerminalRequest(EvidenceModel):
    query: ProtectionOrdersQuery
    guardian_instance_id: Identifier
    guardian_epoch: Epoch
    unaccepted_command: OptionOrderGroupCommand | None = None

    @model_serializer(mode="wrap")
    def preserve_accepted_wire(self, handler):
        wire = handler(self)
        if self.unaccepted_command is None:
            wire.pop("unaccepted_command", None)
        return wire

    @model_validator(mode="after")
    def unaccepted_scope(self):
        if self.unaccepted_command is not None:
            group, query = self.unaccepted_command.order_group, self.query
            require(group.action == "OPEN" and (group.execution_target, group.protection_session_id, group.basket_id,
                    group.round_id, group.plan_hash) == (query.context, query.protection_session_id, query.basket_id,
                    query.round_id, query.plan_hash), "TERMINAL_SCOPE_CONFLICT", "Unaccepted opening must belong to the exact prepared round.")
        return self


def require_current_round_orders(orders, *, now):
    require(0 <= (now - utc_datetime(orders.ownership.as_of)).total_seconds() <= 5,
            "ORDERS_EVIDENCE_STALE", "The round needs current Orders quantities.")
    require(not {"BROKER_JOURNAL_UNAVAILABLE", "BROKER_JOURNAL_LAG"}.intersection(orders.ownership.quality_reasons),
            "ORDER_SOURCE_UNAVAILABLE", "The original order journal is not current.")


def require_round_positions(orders, account, contract_ids, *, now):
    """Verify independently observed positions for reservation-backed rounds."""
    require(account is not None, "ACCOUNT_EVIDENCE_UNAVAILABLE", "Current native position evidence is unavailable.")
    require(account.observation.execution_target == orders.query.context,
            "EXECUTION_TARGET_CHANGED", "Position evidence must cover the exact execution context.")
    account.require_fresh(now, contract_ids=contract_ids)
    require_current_round_orders(orders, now=now)
    scoped = {lot.lot_id: lot for lot in orders.ownership.lots if lot.contract_id in contract_ids}
    observed = {lot.lot_id: lot for lot in account.ownership.lots if lot.contract_id in contract_ids}
    require(scoped == observed, "OWNERSHIP_CHECKPOINT_CHANGED", "Orders and Account disagree on a contract in this round.")
    positions = {row.contract.contract_id: row.signed_contracts for row in account.observation.positions}
    signs = {contract: {lot.signed_remaining_contracts > 0 for lot in scoped.values()
                        if lot.contract_id == contract and lot.signed_remaining_contracts}
             for contract in contract_ids}
    require(all(len(values) <= 1 for values in signs.values()),
            "ROUND_POSITION_MISMATCH", "Offsetting lots cannot prove a reducible position for this round.")
    require(all((contract in positions or account.observation.positions_complete)
                   and positions.get(contract, 0) == sum(lot.signed_remaining_contracts
                       for lot in scoped.values() if lot.contract_id == contract)
                for contract in contract_ids),
            "ROUND_POSITION_MISMATCH", "Native and owned quantities differ for a contract in this round.")
    require(not any(event.contract_id in contract_ids and event.revision_ref in account.unallocated_lifecycle
                    for event in account.observation.lifecycle_events),
            "ROUND_LIFECYCLE_PENDING", "A lifecycle event for this round still affects its quantity.")


def require_terminal_orders(orders, account, *, now, allow_unaccepted=False, allowed_progress=()):
    """Verify the terminal groups and quantities belonging to this round."""
    unresolved = set(orders.ownership.unresolved_order_refs)
    require((bool(orders.groups) or allow_unaccepted) and all(item.order_group.status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
            and not set(item.progress_reasons).difference(allowed_progress)
            and item.order_group.order_group_id not in unresolved for item in orders.groups),
            "TERMINAL_ORDERS_UNRESOLVED", "Every group must have reached its reconciled terminal state.")
    if account is None:
        require_current_round_orders(orders, now=now)
    else:
        contracts = {leg.contract_id for item in orders.groups for leg in item.order_group.legs}
        require_round_positions(orders, account, contracts, now=now)


def require_terminal_flat(orders, account, *, now, allow_unaccepted=False):
    require_terminal_orders(orders, account, now=now, allow_unaccepted=allow_unaccepted)
    if allow_unaccepted:
        require(not orders.groups and not orders.lots and not orders.opening_fills,
                "OPENING_ALREADY_ACCEPTED", "An unaccepted preparation cannot have Orders groups or executions.")
    require(all(lot.signed_remaining_contracts == 0 and lot.reserved_close_contracts == 0 for lot in orders.lots),
            "TERMINAL_EXPOSURE_REMAINS", "Actual owned lots or closing allocations remain.")


class ProtectionTerminalGroup(EvidenceModel):
    group_id: Identifier
    status: Literal["FILLED", "CANCELED", "REJECTED", "EXPIRED"]
    effective_at: str
    raw_receipt_id: Identifier | None = None
    unsent_cancellation: OptionUnsentCancellation | None = None

    @model_serializer(mode="wrap")
    def preserve_native_wire(self, handler):
        wire = handler(self)
        if self.unsent_cancellation is None:
            wire.pop("unsent_cancellation", None)
        if self.raw_receipt_id is None:
            wire.pop("raw_receipt_id", None)
        return wire

    @model_validator(mode="after")
    def terminal_source(self):
        require((self.raw_receipt_id is None) != (self.unsent_cancellation is None),
                "TERMINAL_EVIDENCE_INVALID", "Terminal evidence needs exactly one native fact or local no-send proof.")
        if self.unsent_cancellation is not None:
            proof = self.unsent_cancellation
            require((self.group_id, self.status, self.effective_at) ==
                    (proof.original.order_group.order_group_id, "CANCELED", proof.canceled_at),
                    "UNSENT_CANCELLATION_INVALID", "Local terminal identity differs from its no-send proof.")
        return self


class ProtectionTerminalReceipt(EvidenceModel):
    request: ProtectionTerminalRequest
    orders: ProtectionOrdersEvidence
    account: AccountEvidenceSnapshot | None
    terminal_groups: list[ProtectionTerminalGroup]
    checked_at: str
    receipt_hash: Hash

    @model_validator(mode="after")
    def verify(self):
        require(self.orders.query == self.request.query
                and [item.group_id for item in self.terminal_groups] == sorted({item.order_group.order_group_id for item in self.orders.groups}),
                "TERMINAL_SCOPE_CONFLICT", "Broker terminal evidence must cover every group in this session.")
        cutoff = self.checked_at if self.account is None else self.account.observation.as_of
        require(all(utc_datetime(item.effective_at) <= utc_datetime(cutoff) for item in self.terminal_groups),
                "TERMINAL_EVIDENCE_STALE", "Terminal events must precede the checked source.")
        require_terminal_flat(self.orders, self.account, now=utc_datetime(self.checked_at),
            allow_unaccepted=self.request.unaccepted_command is not None)
        require(self.receipt_hash == digest(self.model_dump(mode="json", exclude={"receipt_hash"})),
                "TERMINAL_EVIDENCE_INVALID", "Terminal receipt contents changed.")
        return self


class ProtectionReplacementRequest(ProtectionTerminalRequest):
    order_group_id: Identifier
    purpose: Literal["REPLACE", "FLATTEN", "OPEN_REPLACE", "PARTIAL_CLOSE", "CANCEL_CLOSE"] = "REPLACE"

    @model_serializer(mode="wrap")
    def preserve_replace_wire(self, handler):
        wire = handler(self)
        if self.unaccepted_command is None:
            wire.pop("unaccepted_command", None)
        if self.purpose == "REPLACE":
            wire.pop("purpose", None)
        return wire


class ReleasedCloseAllocation(EvidenceModel):
    lot_id: Identifier
    leg_id: Identifier
    contracts: int = Field(ge=1)
    consumed_contracts: int = Field(ge=0)

    @model_validator(mode="after")
    def quantities(self):
        require(self.consumed_contracts <= self.contracts, "CLOSE_QUANTITY_EXCEEDED", "An overfill cannot authorize replacement.")
        return self


class ProtectionReplacementReceipt(EvidenceModel):
    request: ProtectionReplacementRequest
    reprice_request: OptionReplaceRequest | None = None
    orders: ProtectionOrdersEvidence
    account: AccountEvidenceSnapshot | None
    terminal_groups: list[ProtectionTerminalGroup]
    allocations: list[ReleasedCloseAllocation]
    checked_at: str
    receipt_hash: Hash

    @model_serializer(mode="wrap")
    def preserve_automatic_replace(self, handler):
        wire = handler(self)
        if self.reprice_request is None:
            wire.pop("reprice_request", None)
        return wire

    @property
    def previous_group(self):
        return next(item.order_group for item in self.orders.groups if item.order_group.order_group_id == self.request.order_group_id)

    @property
    def remaining_groups(self):
        if self.previous_group.action == "OPEN":
            previous = self.previous_group
            filled = {leg.leg_id: sum(fill.contracts for fill in self.orders.opening_fills
                if not fill.is_bust and fill.order_group_id == previous.order_group_id and fill.leg_id == leg.leg_id) for leg in previous.legs}
            quantities = {filled[leg.leg_id] // leg.ratio_qty for leg in previous.legs}
            require(len(quantities) == 1 and all(filled[leg.leg_id] % leg.ratio_qty == 0 for leg in previous.legs),
                    "RESIDUAL_EXPOSURE", "Opening replacement requires matched actual executions.")
            return previous.groups - quantities.pop()
        return min(sum(item.contracts - item.consumed_contracts for item in self.allocations if item.leg_id == leg.leg_id) // leg.ratio_qty
            for leg in self.previous_group.legs)

    @model_validator(mode="after")
    def verify(self):
        require(self.request.unaccepted_command is None and self.request.query == self.orders.query and any(item.order_group.order_group_id == self.request.order_group_id
                for item in self.orders.groups), "REPLACEMENT_SCOPE_CONFLICT", "Replacement proof belongs to another order group.")
        require_terminal_orders(self.orders, self.account, now=utc_datetime(self.checked_at))
        previous = self.previous_group
        if self.reprice_request is not None:
            require(self.reprice_request.context == self.request.query.context and (
                    self.request.purpose in {"REPLACE", "OPEN_REPLACE"}
                    or self.request.purpose == 'FLATTEN' and previous.action == 'REDUCE_RESIDUAL'),
                    "REPLACEMENT_SCOPE_CONFLICT", "A manual price belongs to this exact normal-close reconciliation.")
        flatten = self.request.purpose == "FLATTEN"
        partial = self.request.purpose == 'PARTIAL_CLOSE'
        canceled = self.request.purpose == 'CANCEL_CLOSE'
        opening = self.request.purpose == "OPEN_REPLACE"
        require(not opening or (self.reprice_request is not None and previous.action == "OPEN"),
                "REPLACEMENT_NOT_READY", "Opening replacement needs a retained price instruction.")
        require((flatten or not opening and previous.action=="REDUCE_RESIDUAL" or previous.action == ("OPEN" if opening else "CLOSE"))
                and previous.status in ({'FILLED'} if partial else {"FILLED", "CANCELED", "REJECTED", "EXPIRED"} if flatten else {"CANCELED", "REJECTED", "EXPIRED"})
                and {item.order_group.order_group_id for item in self.orders.groups if item.active_close} in
                    ([set(),{previous.order_group_id}] if partial or canceled else [set() if previous.action == "OPEN" else {previous.order_group_id}])
                and (not canceled or previous.action == 'CLOSE'),
                "REPLACEMENT_NOT_READY", "The terminal predecessor must own the close slot, or be the reconciled opening.")
        cutoff = self.checked_at if self.account is None else self.account.observation.as_of
        require([item.group_id for item in self.terminal_groups] == sorted({item.order_group.order_group_id for item in self.orders.groups})
                and all(utc_datetime(item.effective_at) <= utc_datetime(cutoff) for item in self.terminal_groups),
                "BROKER_TERMINAL_REQUIRED", "Every prior native order must be terminal before the checked source.")
        require((not self.allocations if previous.action == "OPEN" else
                len({item.lot_id for item in self.allocations}) == len(self.allocations)
                and {item.leg_id for item in self.allocations} == {leg.leg_id for leg in previous.legs}
                and all(sum(item.contracts for item in self.allocations if item.leg_id == leg.leg_id) == previous.groups * leg.ratio_qty
                    for leg in previous.legs)), "ALLOCATION_AUTHORITY_CONFLICT", "Released allocations differ from the original close quantities.")
        require(self.receipt_hash == digest(self.model_dump(mode="json", exclude={"receipt_hash"})),
                "REPLACEMENT_EVIDENCE_INVALID", "Replacement receipt contents changed.")
        if partial:
            require(previous.action in {'CLOSE','REDUCE_RESIDUAL'} and self.remaining_groups==0
                and all(item.consumed_contracts==item.contracts for item in self.allocations),
                'PARTIAL_CLOSE_NOT_COMPLETE','Every requested close allocation must be filled before releasing its slot.')
            held={leg.leg_id:sum(lot.signed_remaining_contracts for lot in self.orders.lots if lot.leg_id==leg.leg_id)
                for leg in previous.legs}
            counts={abs(held[leg.leg_id])//leg.ratio_qty for leg in previous.legs}
            require(previous.action=="REDUCE_RESIDUAL" or len(counts)==1 and min(counts)>0 and all(
                held[leg.leg_id]*(1 if leg.side=='SELL' else -1)>0 and abs(held[leg.leg_id])%leg.ratio_qty==0 for leg in previous.legs),
                'PARTIAL_CLOSE_RESIDUAL','Only complete remaining proportional groups can resume protection.')
        return self


from .unaccepted_close import UnacceptedCloseProof


class ProtectionDetails(EvidenceModel):
    session: ProtectionSession
    spec: OptionExecutionSpec
    reservation_id: Identifier | None
    health_reasons: list[str]
    active_close_intent_id: Identifier | None
    close_reason: str | None
    requested_groups: Epoch | None
    intraday_close_requested_at: str | None = None
    selected_leg_ids: list[Identifier] | None = None
    managed_leg_exits: bool = False
    selected_close_retry: bool = False
    orders_evidence: ProtectionOrdersEvidence | None = None
    account_evidence: AccountEvidenceSnapshot | None = None
    market_evidence: OptionMarketEvidence | None = None
    last_evaluation: ProtectionEvaluation | None = None
    priced_quote_times: dict[Identifier, str] = Field(default_factory=dict, max_length=4)
    trailing_active: bool = False
    profit_stage_completed: bool = False
    profit_stage_intent_id: Identifier | None = None
    completed_partial_close_groups: list[Identifier] = Field(default_factory=list,max_length=100)
    leg_stops: dict[str, str] = Field(default_factory=dict)
    leg_targets: dict[str, str] = Field(default_factory=dict)
    trail_mode: OptionTrailMode | None = None
    profit_target_trail: ProfitTargetTrail | None = None
    trail_revision: int = Field(default=0, ge=0)
    trail_activation_pending: bool = False
    close_cancel_group_id: Identifier | None = None
    underlying_stop: str | None = None
    underlying_evidence: UnderlyingSnapshot | None = None
    exit_policy_override: OptionExitPolicy | None = None
    effective_due_at: str | None = None
    overnight_review: dict | None = None
    overnight_approval: dict | None = None
    close_authorization: ProtectionCloseAuthorization | None = None
    unaccepted_close_proof: UnacceptedCloseProof | None = None
    entry_authorization: ProtectionEntryAuthorization | None = None
    terminal_receipt: ProtectionTerminalReceipt | None = None
    never_sent_cancellation: OptionUnsentCancellation | None = None
    replacement_receipt: ProtectionReplacementReceipt | None = None
    residual_exit: bool = False
    recovery: OptionRecovery | None = None

    @model_validator(mode='after')
    def verify_never_sent_cancellation(self):
        require(self.reservation_id is not None or self.entry_authorization is None,
                'ORDER_AUTHORITY_INVALID', 'A directly confirmed opening cannot acquire Risk entry authority.')
        proof=self.never_sent_cancellation
        if proof is not None:
            group=proof.original.order_group
            require(self.session.status=='CLOSED' and proof.issuer=='risk' and group.action=='OPEN'
                and group.execution_target.environment=='PAPER'
                and (group.execution_target,group.protection_session_id,group.round_id,group.plan_hash,group.basket_id)==
                (self.session.execution_target,self.session.protection_session_id,self.session.round_id,self.session.plan_hash,self.spec.basket_id)
                and self.entry_authorization is not None and self.entry_authorization.command==proof.original
                and utc_datetime(proof.canceled_at)>=utc_datetime(proof.original.expires_at)
                and not any(leg.signed_contracts for leg in self.session.actual_legs),
                'UNSENT_CANCELLATION_INVALID','Never-sent closure must bind the exact flat expired original PAPER entry.')
        if self.unaccepted_close_proof is not None:
            group = self.unaccepted_close_proof.original.order_group
            require((group.execution_target, group.protection_session_id, group.round_id, group.plan_hash, group.basket_id) ==
                (self.session.execution_target, self.session.protection_session_id, self.session.round_id,
                 self.session.plan_hash, self.spec.basket_id), 'UNACCEPTED_CLOSE_INVALID', 'Absence proof belongs to another position.')
        return self

    @model_serializer(mode="wrap")
    def preserve_legacy_wire(self, handler):
        wire = handler(self)
        if self.selected_leg_ids is None:wire.pop('selected_leg_ids',None)
        if not self.managed_leg_exits:wire.pop('managed_leg_exits',None)
        if not self.selected_close_retry:wire.pop('selected_close_retry',None)
        for key in ('leg_stops', 'leg_targets', 'underlying_stop', 'underlying_evidence', 'exit_policy_override', 'effective_due_at',
                    'overnight_review', 'overnight_approval', 'intraday_close_requested_at', 'priced_quote_times'):
            if not wire.get(key): wire.pop(key, None)
        if self.trail_mode is None:
            wire.pop('trail_mode', None)
        if self.profit_target_trail is None:
            wire.pop('profit_target_trail', None)
        if not self.trail_revision:
            wire.pop('trail_revision', None)
        if not self.trail_activation_pending:
            wire.pop('trail_activation_pending', None)
        if self.close_cancel_group_id is None:
            wire.pop('close_cancel_group_id', None)
        if self.entry_authorization is None:
            wire.pop("entry_authorization", None)
        if self.terminal_receipt is None:
            wire.pop("terminal_receipt", None)
        if self.never_sent_cancellation is None:
            wire.pop('never_sent_cancellation', None)
        if self.unaccepted_close_proof is None:
            wire.pop('unaccepted_close_proof', None)
        if self.replacement_receipt is None:
            wire.pop("replacement_receipt", None)
        if self.recovery is None:
            wire.pop("recovery", None)
        if not self.residual_exit:
            wire.pop("residual_exit", None)
        if not self.profit_stage_completed:wire.pop('profit_stage_completed',None)
        if self.profit_stage_intent_id is None:wire.pop('profit_stage_intent_id',None)
        if not self.completed_partial_close_groups:wire.pop('completed_partial_close_groups',None)
        return wire


class ClosedProtectionArchive(EvidenceModel):
    details: ProtectionDetails
    retained_payload_hash: Hash
    omitted_observation_fields: list[Literal['account_evidence']] = Field(default_factory=list,max_length=1)
    basis: Literal['RETAINED_CLOSED_FINANCIAL_EVIDENCE'] = 'RETAINED_CLOSED_FINANCIAL_EVIDENCE'
    execution_authority: Literal[False] = False

    @model_validator(mode='after')
    def closed_only(self):
        details=self.details
        require(not self.omitted_observation_fields or details.account_evidence is None,
            'PROTECTION_ARCHIVE_REQUIRED','An omitted observation must not be presented as current Account evidence.')
        require(details.session.status=='CLOSED' and details.terminal_receipt is not None
            and not any(leg.signed_contracts for leg in details.session.actual_legs)
            and details.terminal_receipt.request.query.context==details.session.execution_target
            and details.terminal_receipt.request.query.round_id==details.session.round_id
            and details.terminal_receipt.request.query.protection_session_id==details.session.protection_session_id
            and details.terminal_receipt.request.query.plan_hash==details.session.plan_hash
            and details.terminal_receipt.request.query.basket_id==details.spec.basket_id
            and details.spec.execution_target==details.session.execution_target
            and content_hash('OptionExecutionSpec',details.spec.model_dump(mode='json'))==details.session.plan_hash,
            'PROTECTION_ARCHIVE_REQUIRED','Only a terminal-reconciled flat CLOSED session can be read as an archive.')
        return self


def opening_premium(spec, orders):
    if orders is None:
        return None
    quantities = {leg.leg_id: 0 for leg in spec.legs}
    cash = {leg.leg_id: Decimal(0) for leg in spec.legs}
    with localcontext() as context:
        context.prec = 160
        for fill in orders.opening_fills:
            if not fill.is_bust:
                quantities[fill.leg_id] += fill.contracts
                cash[fill.leg_id] += decimal_value(fill.price) * fill.contracts
        prices = {}
        for leg in spec.legs:
            if not quantities[leg.leg_id]:
                return None
            try:
                prices[leg.contract.contract_id] = decimal_string(cash[leg.leg_id] / quantities[leg.leg_id])
            except OptionDomainError:
                return None  # An unrepresentable average is unknown, never rounded.
        return decimal_string(signed_net(spec.legs, prices))


def partial_user_close_pending(details, *, inventory=None):
    """Does a pending USER quantity leave whole owned groups under protection?"""
    if (details.close_reason != "USER" or not details.active_close_intent_id
            or details.requested_groups is None or getattr(details, "selected_leg_ids", None)
            or getattr(details, "managed_leg_exits", False) or "DELIVERY_REVIEW" in details.health_reasons):
        return False
    if inventory is None:
        inventory = split_inventory(details.spec.legs,
            {leg.leg_id: leg.signed_contracts for leg in details.session.actual_legs})
    return not inventory.residual and 0 < details.requested_groups < inventory.matched_groups


def protection_quote_times(details, accepted_quotes=()):
    times = getattr(details, 'priced_quote_times', {})
    # Existing sessions can recover the source clock from the last successful valuation.
    if not times:
        market = getattr(details, 'market_evidence', None)
        evaluation = getattr(details, 'last_evaluation', None)
        if (market is not None and evaluation is not None and evaluation.liquidation_value is not None
                and evaluation.market_snapshot_hash == market.snapshot_hash):
            times = {quote.contract_id: quote.as_of for quote in market.quotes}
    return times | {quote.contract_id: quote.as_of for quote in accepted_quotes}


def protection_quotes_in_order(details, quotes):
    times = protection_quote_times(details)
    return all(quote.contract_id not in times or utc_datetime(quote.as_of) >= utc_datetime(times[quote.contract_id])
               for quote in quotes)


def evaluate_protection(details, market, *, now, global_halt=False, underlying=None, observation_only=False):
    spec, state = details.spec, details.session
    trail_mode = getattr(details, 'trail_mode', None)
    profit_target_trail = getattr(details, 'profit_target_trail', None)
    actual = {leg.leg_id: leg.signed_contracts for leg in state.actual_legs}
    value, reasons = None, []
    if market is not None:
        managed=getattr(details,'managed_leg_exits',False)
        live_legs=[l.model_copy(update={'ratio':1 if l.ratio>0 else -1}) for l in spec.legs if actual.get(l.leg_id)] if managed else spec.legs
        live_bindings=[b for b in spec.bindings if b.leg_id in {l.leg_id for l in live_legs}]
        scoped=(market.query.legs==spec.legs and market.query.bindings==spec.bindings or managed and
                market.query.legs==live_legs and market.query.bindings==live_bindings)
        require(market.query.context == state.execution_target and scoped and market.query.purpose == "PROTECTION",
                "PROTECTION_SCOPE_CONFLICT", "Market evidence differs from the frozen protection plan.")
        reasons.extend(market.quality_reasons)
        if not market.executable or now >= utc_datetime(market.expires_at):
            reasons.append("MARKET_DATA_UNAVAILABLE")
        elif (not protection_quotes_in_order(details, market.quotes) or
              (trail_mode is not None and not trail_mode.accepts(market.quotes)) or
              (profit_target_trail is not None and not profit_target_trail.accepts(market.quotes))):
            reasons.append('TRAIL_QUOTE_OUT_OF_ORDER')
        else:
            priced = quote_value(market.query.legs, market.quotes, now=now, purpose="LIQUIDATION",
                max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
                allowed_sources=frozenset({(state.execution_target.broker, market.feed)}), execution_target=state.execution_target,
                **({'actual':{l.leg_id:actual[l.leg_id] for l in market.query.legs}} if managed else {}))
            reasons.extend(priced.reasons)
            if priced.value is not None:
                value = decimal_string(priced.value)
    else:
        reasons.append("MARKET_DATA_UNAVAILABLE")
    orders = details.orders_evidence
    if orders is None or any(item.progress_reasons or item.order_group.order_group_id in orders.ownership.unresolved_order_refs
                             for item in orders.groups):
        value = None
        reasons.append('OWNERSHIP_REVIEW_REQUIRED')
    premium = opening_premium(spec, details.orders_evidence)
    inventory = split_inventory(spec.legs, actual)
    residual = bool(inventory.residual) and not getattr(details,'managed_leg_exits',False)
    residual |= "DELIVERY_REVIEW" in details.health_reasons
    if not any(leg.signed_contracts for leg in state.actual_legs):
        value = None
        reasons.append("NO_MATCHED_EXPOSURE")
    allow_profit = value is not None and liquidation_has_depth(spec.legs, market.quotes, actual)
    if value is not None and not allow_profit:
        reasons.append('PROFIT_QUOTE_DEPTH_INSUFFICIENT')
    exit_state = ExitState(decimal_value(state.effective_stop_value),
        decimal_value(state.highwater_value) if state.highwater_value is not None else None, details.trailing_active,
        {key: decimal_value(value) for key, value in details.leg_stops.items()},
        decimal_value(details.underlying_stop) if details.underlying_stop is not None else None,
        {key: decimal_value(value) for key, value in details.leg_targets.items()})
    # Missing actual entry premium only suspends trailing advancement, not a
    # confirmed static stop, take-profit, deadline or manual/emergency close.
    policy = details.exit_policy_override or spec.exit_policy
    if details.effective_due_at:
        policy = OptionExitPolicy.model_validate({**policy.model_dump(mode='json'), 'due_at': details.effective_due_at})
    spot = None
    if policy.rule and policy.rule.mode == 'trailSpot' and value is not None:
        try:
            from .underlying_market import protective_underlying_price
            spot = protective_underlying_price(underlying, spec, market, now)
        except OptionDomainError as exc:
            reasons.append(exc.code)
    if policy.trailing_enabled and premium is None and policy.rule is None:
        reasons.append("ENTRY_PREMIUM_UNKNOWN")
        policy = type(policy).model_validate({**policy.model_dump(mode="json"), "trailing_enabled": False,
            "trailing_activation_profit": None, "trailing_distance": None})
    if policy.profit_gate is not None and allow_profit and not residual:
        from .profit_gate import gated_stop
        stop,reason=gated_stop(spec,policy,details.orders_evidence,value,premium)
        if reason:reasons.append(reason)
        if stop is not None:
            from .exit_evaluator import tighten_stop
            exit_state=tighten_stop(exit_state,decimal_string(max(stop,exit_state.effective_stop)))
    # Intentional leg reductions retain live per-leg guards; original net cash
    # thresholds cannot be applied to a different remaining structure.
    if getattr(details,'managed_leg_exits',False):
        from .exit_evaluator import evaluate_rule
        live={leg.leg_id for leg in state.actual_legs if leg.signed_contracts}
        if global_halt or now>=utc_datetime(policy.due_at) or details.close_reason=='USER' and not getattr(details,'selected_leg_ids',None):
            return ExitDecision('CLOSE','GLOBAL_HALT' if global_halt else 'DUE_AT' if now>=utc_datetime(policy.due_at) else 'MANUAL_CLOSE',exit_state),value,premium,sorted(set(reasons))
        if value is None:return ExitDecision('RECONCILE','MARKET_DATA_UNAVAILABLE',exit_state),value,premium,sorted(set(reasons))
        require(policy.rule is not None and policy.rule.mode in {'any','trailLeg'},
            'SELECTED_CLOSE_RULE_UNSUPPORTED','Selected exits require independent per-leg protection.')
        raw=policy.model_dump(mode='json')
        raw['rule']['leg_prices']=[p for p in raw['rule']['leg_prices'] if p['leg_id'] in live]
        if not raw['rule']['leg_prices']:return ExitDecision('HOLD',None,exit_state),value,premium,sorted(set(reasons))
        live_policy=OptionExitPolicy.model_validate(raw)
        quotes={leg.leg_id:{'bid':q.bid,'ask':q.ask} for leg in spec.legs if leg.leg_id in live
            for q in market.quotes if q.contract_id==leg.contract.contract_id}
        decision=evaluate_rule(live_policy,exit_state,value,quotes,None,per_leg_only=True,trail_mode=trail_mode,
                               allow_profit=allow_profit)
        if details.close_reason=='USER' and decision.action!='CLOSE':decision=ExitDecision('CLOSE','MANUAL_CLOSE',decision.state)
        return decision,value,premium,sorted(set(reasons))
    partial_user_close = partial_user_close_pending(details, inventory=inventory)
    decision = evaluate_exit(policy, exit_state, now=now, liquidation_value=value,
        actual_entry_signed_premium=premium, residual_exposure=residual,
        emergency_reason="GLOBAL_HALT" if global_halt else None,
        manual_close=details.close_reason == "USER" and not partial_user_close,
        leg_quotes={leg.leg_id: {'bid': quote.bid, 'ask': quote.ask} for leg in spec.legs for quote in market.quotes
            if quote.contract_id == leg.contract.contract_id} if value is not None else None,
        underlying_price=spot, trail_mode=trail_mode, allow_profit=allow_profit)
    if profit_target_trail is not None and value is not None:
        decision, trail_reason = follow_profit_target(profit_target_trail, decision, value=value, premium=premium,
            initial_stop=spec.exit_policy.initial_stop_value, quotes=market.quotes,
            can_activate=details.active_close_intent_id is None and not details.residual_exit and not details.recovery,
            allow_peak=allow_profit)
        if trail_reason:
            reasons.append(trail_reason)
    # A limited manual exit stays actionable while a fresh protective trigger
    # can cover the remaining groups under the very same intent.
    if partial_user_close and decision.action in {"HOLD", "RECONCILE"}:
        decision = ExitDecision("CLOSE", "MANUAL_CLOSE", decision.state)
    gate=policy.profit_gate
    if (allow_profit and decision.action=='HOLD' and gate is not None and gate.stage_close_groups is not None
            and not details.profit_stage_completed and details.active_close_intent_id is None
            and inventory.matched_groups>gate.stage_close_groups):
        from .profit_gate import gated_stop
        stage_floor,_=gated_stop(spec,policy,details.orders_evidence,value,premium,activation=gate.stage_profit_cash_per_group)
        if stage_floor is not None:
            decision=ExitDecision('CLOSE','PROFIT_STAGE',decision.state)
    return decision, value, premium, sorted(set(reasons))


def reconcile_protection(details, orders, account, *, now):
    """Reduce verified Orders quantities plus independent Account observations.

    Neither zero quantity, terminal parent status nor lease recovery is a
    terminal-release proof. This reducer never emits CLOSED or a send permit.
    """
    state, spec, query = details.session, details.spec, orders.query
    require((query.context, query.protection_session_id, query.basket_id, query.round_id, query.plan_hash) ==
            (state.execution_target, state.protection_session_id, spec.basket_id, state.round_id, state.plan_hash),
            "PROTECTION_SCOPE_CONFLICT", "Observed Orders facts differ from the frozen protection session.")
    contracts = {leg.leg_id: leg.contract.contract_id for leg in spec.legs}
    actual = {leg.leg_id: 0 for leg in spec.legs}
    for lot in orders.lots:
        require(contracts.get(lot.leg_id) == lot.contract_id, "PROTECTION_SCOPE_CONFLICT", "Owned lot differs from its frozen leg.")
        actual[lot.leg_id] += lot.signed_remaining_contracts
    inventory = split_inventory(spec.legs, actual)
    reasons = {reason for item in orders.groups for reason in item.progress_reasons}
    group_ids = {item.order_group.order_group_id for item in orders.groups}
    if group_ids.intersection(orders.ownership.unresolved_order_refs):
        reasons.add("ORDER_STATE_UNRESOLVED")
    unresolved = bool(reasons)
    if not 0 <= (now - utc_datetime(orders.ownership.as_of)).total_seconds() <= 5:
        reasons.add("ORDERS_EVIDENCE_STALE")
        unresolved = True
    lifecycle = False
    try:
        require_current_round_orders(orders, now=now)
    except OptionDomainError as exc:
        reasons.add(exc.code)
        unresolved = True
    if account is not None:
        require(account.observation.execution_target == query.context, "EXECUTION_TARGET_CHANGED", "Account evidence differs from protection context.")
        lifecycle = any(event.contract_id in set(contracts.values()) and
            event.revision_ref in account.unallocated_lifecycle for event in account.observation.lifecycle_events)
        if lifecycle:
            reasons.add("DELIVERY_REVIEW")
    active = [item.order_group.order_group_id for item in orders.groups if item.active_close]
    require(len(active) <= 1, "CLOSE_OWNERSHIP_CONFLICT", "Multiple Orders close slots exist for this session.")
    nonzero = any(actual.values())
    deliberate = getattr(details,'managed_leg_exits',False) and all(actual.get(l.leg_id,0)*l.ratio>=0
        and abs(actual.get(l.leg_id,0))<=abs(l.ratio)*spec.groups for l in spec.legs)
    if inventory.residual and not deliberate or lifecycle:
        status = "RESIDUAL_EXPOSURE"
        reasons.add("RESIDUAL_RECONCILIATION_REQUIRED")
    elif unresolved:
        status = "RECOVERING"
    elif (not nonzero and details.active_close_intent_id is None
            and within_entry_window(spec, now)
            and any(item.order_group.action == "OPEN" and item.reprice_request is not None for item in orders.groups)):
        status = "PREPARED"
    elif not nonzero and (orders.lots or any(leg.signed_contracts for leg in state.actual_legs)
            or (orders.groups and all(item.order_group.status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
                for item in orders.groups))):
        status = "FLAT_PENDING_RECONCILE"
        reasons.add("TERMINAL_RECONCILIATION_REQUIRED")
    elif active:
        status = "EXIT_WORKING"
    elif details.active_close_intent_id:
        status = "EXIT_REQUESTED"
    elif nonzero:
        status = "ARMED"
    else:
        status = "PREPARED"
    # Market evaluation and Orders dispatch are subsequent integrations. Merely
    # consuming fills must not claim that the full Guardian is ready for entry.
    reasons.update({"MARKET_EVALUATION_REQUIRED", "EXIT_EXECUTION_REQUIRED"})
    return dict(status=status, actual_legs=[dict(leg_id=key, signed_contracts=actual[key]) for key in sorted(actual)],
                active_close_group_id=active[0] if active else None), sorted(reasons)


def completed_partial_reduction(details,receipt,released,*,now):
    """Resume protection after a filled reduction or explicit cancellation."""
    previous=receipt.previous_group
    if previous.order_group_id in details.completed_partial_close_groups:return None
    state=details.session
    canceled = receipt.request.purpose == 'CANCEL_CLOSE'
    require((receipt.request.purpose=='PARTIAL_CLOSE' or canceled and details.close_cancel_group_id==previous.order_group_id)
        and receipt.orders.query==released.query
        and (released.query.context,released.query.protection_session_id,released.query.plan_hash)==
            (state.execution_target,state.protection_session_id,state.plan_hash)
        and details.active_close_intent_id==previous.intent_id and details.close_authorization is not None
        and details.close_authorization.command.order_group.order_group_id==previous.order_group_id,
        'PARTIAL_CLOSE_SCOPE_CHANGED','Completion must retain the exact pending reduction and frozen plan.')
    def groups_without_released_slot(orders):
        return [item.model_dump(exclude={'resource_version', 'active_close'})
                if item.order_group.order_group_id == previous.order_group_id else item.model_dump()
                for item in orders.groups]

    require(groups_without_released_slot(released) == groups_without_released_slot(receipt.orders)
        and released.lots == receipt.orders.lots and released.opening_fills == receipt.orders.opening_fills
        and not any(item.active_close for item in released.groups),
        'PARTIAL_CLOSE_EVIDENCE_CHANGED','A native correction or another close requires fresh reconciliation.')
    require_terminal_orders(released,receipt.account,now=now)
    updates,reasons=reconcile_protection(details,released,receipt.account,now=now)
    require(canceled or updates['status'] not in {'RECOVERING','RESIDUAL_EXPOSURE','FLAT_PENDING_RECONCILE'},
        'PARTIAL_CLOSE_EVIDENCE_CHANGED','The remaining owned lots must form complete groups.')
    remaining=None if details.requested_groups is None else max(0,details.requested_groups-previous.groups)
    clear=canceled or remaining==0
    status = updates['status'] if canceled and updates['status'] in {'RECOVERING','RESIDUAL_EXPOSURE'} else 'ARMED'
    updates.update(status=status if clear else 'EXIT_REQUESTED',active_close_group_id=None)
    stage=details.profit_stage_completed or not canceled and details.profit_stage_intent_id==previous.intent_id
    return dict(session=updates,orders_evidence=released.model_dump(mode='json'),
        account_evidence=receipt.account.model_dump(mode='json') if receipt.account is not None else None,
        health_reasons=reasons,active_close_intent_id=None if clear else details.active_close_intent_id,
        close_reason=None if clear else details.close_reason,requested_groups=None if clear else remaining,
        close_authorization=None,replacement_receipt=None,profit_stage_completed=stage,profit_stage_intent_id=None,
        close_cancel_group_id=None,intraday_close_requested_at=None if canceled else details.intraday_close_requested_at,
        selected_leg_ids=None if clear else getattr(details,'selected_leg_ids',None),
        completed_partial_close_groups=[*details.completed_partial_close_groups,previous.order_group_id])


class OptionProtectionClient(OptionServiceHttpClient):
    async def copilot_assessment(self, request, *, event_type='ORDER_INTENT', event_key=None, order_ids=(), event_data=None):
        return await self._response('/internal/options/v1/reservations/copilot-assessment',request.context,
            {'request':request.model_dump(mode='json'),'eventType':event_type,'eventKey':event_key,'orderIds':list(order_ids),'eventData':event_data or {}},timeout=55)

    async def track_confirmed_open(self, request) -> ProtectionDetails:
        from .confirmed_open import ConfirmedOptionOpen
        request = ConfirmedOptionOpen.model_validate(request.model_dump(mode="json"))
        scope = request.scope()
        result = ProtectionDetails.model_validate(await self._response(
            "/internal/options/v1/protection-sessions/confirmed-open", scope.context, request.model_dump(mode="json")))
        require(result.session.protection_session_id == scope.protection_session_id and result.spec == request.spec
                and result.reservation_id is None, "PROTECTION_SCOPE_CONFLICT", "Risk is tracking another opening.")
        return result

    error_prefix = "PROTECTION"

    async def close_permit(self, intent_id, permit_id, target):
        result = ClosePermit.model_validate(await self._response(
            "/internal/options/v1/close-intents/" + quote(intent_id, safe="") + "/permit", target,
            query_params={"close_permit_id": permit_id}))
        require(result.permit_id == permit_id and result.execution_target == target,
                "CLOSE_PERMIT_MISMATCH", "Risk returned another close permit.")
        return result

    async def _read(self, session_id, target, operation=None, request=None):
        require(type(session_id) is str and 0 < len(session_id) <= 128,
                "PROTECTION_REQUEST_INVALID", "A protection session ID is required.")
        path = "/internal/options/v1/protection-sessions/" + quote(session_id, safe="")
        result = ProtectionDetails.model_validate(await self._response(
            path + "/" + operation if operation else path, target,
            request.model_dump(mode="json") if request else None, expected_status=202 if operation == "close-requests" else 200))
        require(result.session.execution_target == target and result.session.protection_session_id == session_id,
                "EXECUTION_TARGET_CHANGED", "Risk returned another protection session.")
        return result

    async def get(self, session_id: str, target: ExecutionTarget) -> ProtectionDetails:
        return await self._read(session_id, ExecutionTarget.model_validate(target.model_dump(mode="json")))

    async def closed_archive(self, session_id: str, target: ExecutionTarget) -> ClosedProtectionArchive:
        target=ExecutionTarget.model_validate(target.model_dump(mode='json'))
        require(type(session_id) is str and 0<len(session_id)<=128,'PROTECTION_REQUEST_INVALID','An exact archive ID is required.')
        raw=await self._response('/internal/options/v1/protection-sessions/'+quote(session_id,safe='')+'/archive',target)
        result=ClosedProtectionArchive.model_validate(raw,context={'closed_archive_financial_evidence':True})
        require(result.details.session.execution_target==target and result.details.session.protection_session_id==session_id,
            'EXECUTION_TARGET_CHANGED','Risk returned another protection archive.')
        return result

    async def review_overnight(self, session_id, context):
        return await self._read(session_id, context, 'overnight-review', context)

    async def approve_overnight(self, session_id, request):
        return await self._read(session_id, request.context, 'overnight-approval', request)

    async def tighten(self, session_id: str, request: ProtectionTighten) -> ProtectionDetails:
        checked = ProtectionTighten.model_validate(request.model_dump(mode="json"))
        return await self._read(session_id, checked.context, "tighten", checked)

    async def revise_holding(self, session_id: str, request: ProtectionHoldingRevision) -> ProtectionDetails:
        return await self._read(session_id, request.context, 'holding-revision', request)

    async def set_trail(self, session_id: str, request: ProtectionTrailToggle) -> ProtectionDetails:
        checked = ProtectionTrailToggle.model_validate(request.model_dump(mode="json"))
        return await self._read(session_id, checked.context, "trail-mode", checked)

    async def replace_close(self, session_id, group_id, request):
        from .models import CommandAccepted
        result = CommandAccepted.model_validate(await self._response(
            "/internal/options/v1/protection-sessions/" + quote(session_id, safe="") + "/replace/" + quote(group_id, safe=""),
            request.context, request.model_dump(mode="json"), expected_status=202))
        require((result.command_id, result.resource_id) == (request.command_id, group_id),
                "REPLACEMENT_SCOPE_CONFLICT", "Risk accepted another replacement request.")
        return result

    async def cancel_active_close(self, session_id, group_id, request):
        return await self._read(session_id, request.context, 'cancel-close/' + quote(group_id, safe=''), request)

    async def request_close(self, session_id: str, request: ProtectionCloseRequest) -> ProtectionDetails:
        checked = ProtectionCloseRequest.model_validate(request.model_dump(mode="json"))
        return await self._read(session_id, checked.context, "close-requests", checked)
