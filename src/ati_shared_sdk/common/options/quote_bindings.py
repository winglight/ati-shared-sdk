"""Resolve frozen economic legs through the caller's own Market environment."""

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContract, OptionContractKey, QualificationRequest

from .errors import require
from .market_reads import market_scope


async def frozen_quote_bindings(market, spec):
    contracts = tuple(OptionContract(canonical_id=leg.contract.contract_id,
        key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'})), last_trade_at=None,
        exercise_cutoff_at=None, calendar_version=None, status='UNKNOWN') for leg in spec.legs)
    resolved = await market.resolve(spec.execution_target, QualificationRequest(
        **dataclass_to_payload(market_scope(spec.execution_target)), contracts=contracts))
    frozen = {item.contract_id: item for item in spec.bindings}
    bindings = []
    for result in resolved.results:
        require(result.status == 'EXACT' and result.binding is not None,
                'CONTRACT_QUALIFICATION_REQUIRED', 'Quote contracts must resolve exactly.')
        binding, original = result.binding, frozen.get(result.canonical_id)
        require(binding.canonical_id == result.canonical_id and binding.account_scope == spec.execution_target.account_id
                and binding.environment == spec.execution_target.environment.lower(),
                'EXECUTION_TARGET_CHANGED', 'Quote qualification differs from the requested account or contract.')
        require(original is not None and (binding.broker_contract_id, binding.local_symbol, binding.exchange) ==
                (original.provider_contract_id, original.local_symbol, original.exchange),
                'CONTRACT_BINDING_CHANGED', 'Quote qualification differs from the frozen contract.')
        bindings.append(binding)
    require(len(bindings) == len(contracts) and {item.canonical_id for item in bindings} == set(frozen),
            'CONTRACT_QUALIFICATION_REQUIRED', 'Every frozen quote contract must resolve exactly once.')
    return tuple(bindings)
