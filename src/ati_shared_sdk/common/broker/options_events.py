"""Single conversion boundary from adapter observations to private Orders facts."""

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk.options_events import OptionNativeInterpretation

from ..options.order_events import BrokerFactBatch


def native_event_facts(value: OptionNativeInterpretation) -> BrokerFactBatch:
    value = option_from_payload(OptionNativeInterpretation, dataclass_to_payload(value))
    def correlation(order_id):
        return dict(client_order_ref=value.client_order_ref, broker_order_id=order_id,
                    broker_order_session_key=value.session_key)
    def revision_identity(item):
        if item.revision is None:
            return item.execution_id, 1
        # Only the adapter's explicit native revision authority links versions.
        # Raw evidence and the SDK item retain the full delivered (.02, ...) ID.
        item.revision.check_native_id(item.execution_id)
        return item.revision.original_execution_id, item.revision.revision
    facts = []
    if value.client_order_ref is not None:
        facts.append(dict(kind="LINK", correlation=correlation(value.order_id), leg_id=None))
        for leg in value.legs:
            if leg.order_id != value.order_id:
                facts.append(dict(kind="LEG_LINK", correlation=correlation(leg.order_id), contract_id=leg.contract_id))
    legs = {leg.order_id: leg for leg in value.legs}
    for execution in value.executions:
        leg = legs[execution.order_id]
        execution_id, revision = revision_identity(execution)
        fact = dict(kind="EXECUTION", correlation=correlation(leg.order_id),
            broker_execution_id=execution_id, contract_id=leg.contract_id, leg_id=None,
            revision=revision, side=leg.side, contracts=execution.contracts, price=execution.price,
            multiplier=leg.multiplier, effective_at=execution.effective_at, is_bust=False)
        if execution.origin is not None: fact["native_evidence"] = dataclass_to_payload(execution.origin)
        facts.append(fact)
    for fee in value.fees:
        leg = legs[fee.order_id]
        execution_id, revision = revision_identity(fee)
        facts.append(dict(kind="FEE", correlation=correlation(leg.order_id),
            broker_execution_id=execution_id, contract_id=leg.contract_id, leg_id=None,
            revision=revision, fee_cash=fee.fee_cash, currency=fee.currency, status="PROVISIONAL", effective_at=fee.effective_at))
    if value.status is not None:
        fact = dict(kind="STATUS", correlation=correlation(value.order_id), status=value.status, effective_at=value.effective_at)
        if value.status_contract_id is not None:
            fact.update(kind="LEG_STATUS", contract_id=value.status_contract_id)
        facts.append(fact)
    return BrokerFactBatch(kind="BATCH", facts=facts)
