"""Distinguish renewable market observations from changed/expired model terms."""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.model_entry import OptionModelEntryEvidence, OptionModelEntryPolicy, MODEL_ENTRY_VERSION
from ati_shared_sdk.common.options.model_market import OptionModelInputEvidence, OptionModelInputQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec


@pytest.mark.parametrize('changed,elapsed,code', [
    (False, 1, 'MODEL_INPUT_STALE'),
    (False, 3600, 'TARGET_EXPIRED'),
    (True, 1, 'MODEL_INPUT_CHANGED'),
])
def test_model_quote_expiry_does_not_disguise_changed_scope(golden, changed, elapsed, code):
    payload = deepcopy(golden['plan']['spec'])
    payload['algorithm_versions']['entry'] = MODEL_ENTRY_VERSION
    payload['order_policy']['max_adverse_slippage'] = '0'
    payload['template_pins'].append(dict(template_id='test-model-T05', version=1, kind='PRICING', content_hash='a' * 64))
    spec = OptionExecutionSpec.model_validate(payload)
    now = utc_datetime('2026-10-05T14:00:00Z')
    terms = OptionModelEntryPolicy(spec_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')),
        template_pin=next(pin for pin in spec.template_pins if pin.kind == 'PRICING'), kind='T05',
        target_at=utc_string(now + timedelta(hours=1)), adverse_buffer='0',
        profit_cap=dict(target_prices=['603'], iv_shift_decimal='0', minimum_profit_cash='10',
            round_trip_fee_bound_cash='7.8', exit_spread_bound_cash='2', cash_basis='TOTAL_GROUPS'))
    request = OptionEntryRequest(context=spec.execution_target, spec=spec, model_policy=terms,
        command_id='freshness-command', round_id='freshness-round', order_group_id='freshness-group', intent_id='freshness-intent')
    query = OptionModelInputQuery(context=request.context, legs=spec.legs, bindings=spec.bindings,
        purpose='ENTRY', groups=spec.groups + int(changed), risk_budget_cash=spec.risk_policy.max_loss_cash,
        max_age_ms=spec.entry_policy.max_quote_age_ms, max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
        profit_cap=terms.profit_cap)
    # Only the scope/time boundary is under test; no calculation may run after
    # this observation expires, even when the rest of its proof is retained.
    market = object()
    inputs = OptionModelInputEvidence.model_construct(query=query, market=market,
        expires_at=utc_string(now + timedelta(seconds=1)))
    proof = OptionModelEntryEvidence.model_construct(inputs=inputs,
        policy_hash=digest(terms.model_dump(mode='json')), calculation={})
    with pytest.raises(OptionDomainError) as rejected:
        proof.price(request, market, SimpleNamespace(), now=now + timedelta(seconds=elapsed))
    assert rejected.value.code == code
