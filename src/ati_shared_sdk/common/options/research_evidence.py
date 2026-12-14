"""Private, bounded Orders evidence for Local research publication."""

from pydantic import Field, model_validator, model_serializer

from .account_evidence import EvidenceModel, Hash, Identifier, account_key
from .canonical import digest, utc_datetime
from .errors import require
from .entry_preflight import EntryPreflightEvidence
from .execution_identity import option_execution_key
from .models import FeeRevision, Fill
from .order_events import LegExecutionFact
from .ownership import owned_lot_id
from .protection import ProtectionOrdersEvidence
from .delivery_lots import OwnedDeliveryLot
from .round_cashflows import RoundLifecycleEffect, DeliveryExitFacts


RESEARCH_GROUP_HISTORY_MEDIA_TYPE = 'application/vnd.ati.options.research-with-group-history+json'


class ExternalOptionClose(EvidenceModel):
    """An attributed native exit without a managed submission or order group."""

    lot_id: Identifier
    leg_id: Identifier
    receipt_id: Identifier
    execution_key: Identifier
    execution: LegExecutionFact


class ResearchGroupHistory(EvidenceModel):
    group_id: Identifier
    created_at: str
    terminal_at: str | None = None
    unsent_reason: Identifier | None = None
    entry_preflight: EntryPreflightEvidence | None = None

    @model_serializer(mode='wrap')
    def retain_existing_wire(self, handler):
        value = handler(self)
        if value.get('entry_preflight') is None:
            value.pop('entry_preflight', None)
        return value

    @model_validator(mode="after")
    def clocks(self):
        utc_datetime(self.created_at)
        if self.terminal_at is not None:
            utc_datetime(self.terminal_at)
        require(self.unsent_reason is None or self.terminal_at is not None,
                "RESEARCH_GROUP_HISTORY_INVALID", "An unsent cancellation needs its original timestamp.")
        return self


class ResearchRoundEvidence(EvidenceModel):
    protection: ProtectionOrdersEvidence
    fills: list[Fill] = Field(max_length=10000)
    fee_revisions: list[FeeRevision] = Field(max_length=10000)
    lifecycle_effects: list[RoundLifecycleEffect] = Field(default_factory=list, max_length=10000)
    delivery_lots: list[OwnedDeliveryLot] = Field(default_factory=list, max_length=10000)
    delivery_exits: list[DeliveryExitFacts] = Field(default_factory=list, max_length=10000)
    external_closes: list[ExternalOptionClose] = Field(default_factory=list, max_length=10000)
    group_history: list[ResearchGroupHistory] = Field(default_factory=list, max_length=10000)
    checkpoint: Hash

    @model_serializer(mode='wrap')
    def retain_existing_wire(self, handler):
        value = handler(self)
        for key in ('lifecycle_effects', 'delivery_lots', 'delivery_exits', 'external_closes', 'group_history'):
            if not value[key]:
                value.pop(key)
        return value

    @model_validator(mode="after")
    def valid(self):
        body = self.model_dump(mode="json", exclude={"checkpoint"})
        require(self.checkpoint == digest(body), "RESEARCH_EVIDENCE_CHANGED", "Research evidence differs from its checkpoint.")
        groups = {item.order_group.order_group_id: item.order_group for item in self.protection.groups}
        history_ids = {item.group_id for item in self.group_history}
        require(len(history_ids) == len(self.group_history) and history_ids <= groups.keys(),
                "RESEARCH_GROUP_HISTORY_INVALID", "History belongs to the exact retained order groups.")
        identities = set()
        for fill in self.fills:
            group = groups.get(fill.order_group_id)
            leg = next((item for item in group.legs if item.leg_id == fill.leg_id), None) if group else None
            require(leg is not None and (fill.contract_id, fill.side) == (leg.contract_id, leg.side),
                    "RESEARCH_FILL_SCOPE_CHANGED", "Research execution differs from its retained group and leg.")
            require(fill.fill_id not in identities, "RESEARCH_FILL_SCOPE_CHANGED", "Return one current revision per execution.")
            identities.add(fill.fill_id)
        require(all(fee.fill_id in identities for fee in self.fee_revisions)
                and len({fee.fill_id for fee in self.fee_revisions}) == len(self.fee_revisions),
                "RESEARCH_FEE_SCOPE_CHANGED", "Return one current fee revision per known execution.")
        query = self.protection.query
        lots = {lot.lot_id: lot for lot in self.protection.lots}
        opening = {owned_lot_id(query.context, fill.fill_id): fill for fill in self.fills
                   if groups[fill.order_group_id].action == 'OPEN'}
        managed = {option_execution_key(query.context, fill.broker_execution_id, fill.contract_id) for fill in self.fills}
        external = set()
        for close in self.external_closes:
            fact, lot = close.execution, lots.get(close.lot_id)
            key = option_execution_key(query.context, fact.broker_execution_id, fact.contract_id)
            entry = opening.get(close.lot_id)
            require(lot is not None and (lot.leg_id, lot.contract_id) == (close.leg_id, fact.contract_id)
                    and entry is not None and entry.side != fact.side and entry.multiplier == fact.multiplier
                    and fact.correlation.client_order_ref is None and not fact.is_bust and close.execution_key == key
                    and key not in managed and key not in external,
                    'RESEARCH_FILL_SCOPE_CHANGED', 'External executions must uniquely reduce an owned round lot.')
            external.add(key)
        effect_ids = [(item.source, item.activity_id) for item in self.lifecycle_effects]
        require(len(effect_ids) == len(set(effect_ids)) and all(effect.context == query.context
                and all((item.basket_id, item.round_id) == (query.basket_id, query.round_id)
                    and item.lot_id in lots and (item.leg_id, item.contract_id) == (lots[item.lot_id].leg_id, lots[item.lot_id].contract_id)
                    for item in effect.attributions) for effect in self.lifecycle_effects),
                'PERFORMANCE_LIFECYCLE_INVALID', 'Lifecycle effects must belong to this exact frozen round and owned lot.')
        require(len({item.lot_id for item in self.delivery_lots}) == len(self.delivery_lots)
                and all((item.basket_id, item.round_id) == (query.basket_id, query.round_id)
                    and item.source_option_lot_id in lots
                    and (item.leg_id, item.contract_id) == (lots[item.source_option_lot_id].leg_id, lots[item.source_option_lot_id].contract_id)
                    for item in self.delivery_lots)
                and len({item.request.command_id for item in self.delivery_exits}) == len(self.delivery_exits)
                and all(account_key(item.request.context) == account_key(query.context)
                    and (item.request.basket_id, item.request.round_id) ==
                    (query.basket_id, query.round_id) for item in self.delivery_exits),
                'PERFORMANCE_STOCK_INVALID', 'Delivery balances and executions must belong to this exact round.')
        executions = [fill for item in self.delivery_exits for fill in item.executions]
        require(len(executions) <= 10000 and len({item.fill_id for item in executions}) == len(executions)
                and len({item.broker_execution_id for item in executions}) == len(executions),
                'PERFORMANCE_STOCK_INVALID', 'Return each native stock execution once within the evidence bound.')
        return self
