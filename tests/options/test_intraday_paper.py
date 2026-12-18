"""Synthetic cross-service contract tests. No broker or local authority is contacted."""
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen, copilot_structure
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.intraday_paper import PaperEntryAuthorityClient, PaperEntryAuthorityQuery
from ati_shared_sdk.common.options.models import EconomicLeg


SCHEDULED = 'auto_cp_' + '1' * 48
LEGACY = 'auto_' + '1' * 48


def paper(golden, *, order_id=SCHEDULED, symbol='SPY', expiry='2026-10-05', groups=2, ratio=1,
          environment='PAPER', due_at='2026-10-05T19:45:00Z'):
    raw = golden['plan']['spec']
    raw.update(groups=groups, legs=raw['legs'][:1], bindings=raw['bindings'][:1])
    raw['execution_target']['environment'] = environment
    raw['legs'][0]['ratio'] = ratio
    contract = raw['legs'][0]['contract']
    contract.update(underlying=symbol, expiry=expiry)
    contract['contract_id'] = 'opt_' + content_hash('CanonicalContract', contract)
    raw['bindings'][0].update(contract_id=contract['contract_id'], environment=environment, metadata_hash=digest(contract))
    raw['exit_policy']['due_at'] = due_at
    raw['confirmation']['manual_override_reason'] = 'LOCAL_PAPER_AUTOMATION_GRANT'
    return ConfirmedOptionOpen(order_id=order_id, spec=raw, automation_grant_id='a' * 64)


@pytest.mark.parametrize('symbol,expiry', [('SPY', '2026-10-05'), ('IWM', '2026-11-04')])
def test_copilot_keeps_the_exact_limit_plan_and_group_count(golden, symbol, expiry):
    opening = paper(golden, symbol=symbol, expiry=expiry)
    assert copilot_structure(opening.spec.legs) == 'LONG'
    group = opening.command(1).order_group
    assert group.plan_hash == opening.scope().plan_hash
    assert group.groups == 2 and group.signed_limit == '1.3'
    assert group.round_id == SCHEDULED


@pytest.mark.parametrize('options', [
    dict(order_id=LEGACY, groups=1), dict(order_id=LEGACY, symbol='QQQ'), dict(order_id='auto_cp_bad'),
    dict(environment='LIVE'), dict(groups=5), dict(expiry='2026-11-05'), dict(expiry='2026-10-04'),
    dict(ratio=-1), dict(due_at='2026-10-06T14:35:00Z'),
])
def test_legacy_or_out_of_scope_orders_cannot_claim_copilot(golden, options):
    with pytest.raises(ValueError, match='PAPER_SCOPE_INVALID|QUANTITY_EXCEEDED|UNSUPPORTED_STRUCTURE'):
        paper(golden, **options)


def test_contract_limit_applies_even_with_a_larger_native_risk_limit(golden):
    golden['plan']['spec']['risk_policy'].update(max_contracts=101, max_loss_cash='14000')
    assert paper(golden, groups=100).command(1).order_group.groups == 100
    with pytest.raises(ValueError, match='PAPER_SCOPE_INVALID'):
        paper(golden, groups=101)


def vertical(golden, *, right='C', groups=1, order_id=SCHEDULED, symbol='SPY'):
    raw = golden['plan']['spec']
    raw['groups'] = groups
    raw['confirmation']['manual_override_reason'] = 'LOCAL_PAPER_AUTOMATION_GRANT'
    for leg, binding in zip(raw['legs'], raw['bindings']):
        if right == 'P':
            leg['ratio'] *= -1
        contract = leg['contract']
        contract.update(underlying=symbol, expiry=raw['entry_policy']['trade_date'], right=right)
        contract['contract_id'] = 'opt_' + content_hash('CanonicalContract', contract)
        binding.update(contract_id=contract['contract_id'], metadata_hash=digest(contract))
    return ConfirmedOptionOpen(order_id=order_id, spec=raw, automation_grant_id='a' * 64)


@pytest.mark.parametrize('right,groups', [('C', 1), ('P', 2)])
def test_copilot_accepts_whole_debit_vertical_groups_at_the_combined_loss_bound(golden, right, groups):
    raw = golden['plan']['spec']
    raw['risk_policy'].update(max_contracts=2 * groups, max_loss_cash=str(132 * groups))
    raw['order_policy']['max_adverse_slippage'] = '0.02'
    opening = vertical(golden, right=right, groups=groups)
    assert copilot_structure(opening.spec.legs[::-1]) == 'DEBIT_VERTICAL'
    group = opening.command(1).order_group
    assert group.groups == groups and group.signed_limit == '1.3'
    sides = ['BUY', 'SELL'] if right == 'C' else ['SELL', 'BUY']
    assert [(leg.side, leg.ratio_qty) for leg in group.legs] == [(side, 1) for side in sides]


@pytest.mark.parametrize('change', [
    dict(underlying='QQQ'), dict(expiry='2026-10-08'), dict(right='P'), dict(strike='600'),
    dict(multiplier=10), dict(deliverable_id='ADJUSTED'), dict(currency='CAD'),
    dict(exercise_style='EUROPEAN'), dict(settlement='CASH'),
])
def test_copilot_structure_rejects_nonmatching_contracts(golden, change):
    first, second = [EconomicLeg.model_validate(leg) for leg in golden['plan']['spec']['legs']]
    changed = second.contract.model_dump(mode='json') | change
    changed['contract_id'] = 'opt_' + content_hash('CanonicalContract', changed)
    other = second.model_copy(update=dict(contract=second.contract.model_copy(update=changed)))
    with pytest.raises(OptionDomainError, match='PAPER_SCOPE_INVALID'):
        copilot_structure([first, other])


@pytest.mark.parametrize('ratios', [(), (-1,), (-1, 1), (1, 1), (1, -2), (1, -1, 1)])
def test_copilot_rejects_credit_naked_and_unmatched_legs(golden, ratios):
    legs = [EconomicLeg.model_validate(leg) for leg in golden['plan']['spec']['legs']]
    with pytest.raises(OptionDomainError, match='PAPER_SCOPE_INVALID'):
        copilot_structure([legs[i % 2].model_copy(update=dict(ratio=r)) for i, r in enumerate(ratios)])


@pytest.mark.parametrize('groups,contracts,loss,slip', [
    (1, 1, '260', '0'), (2, 3, '260', '0'), (51, 102, '7000', '0'),
    (1, 2, '131.99', '0.02'), (2, 4, '263.99', '0.02'), (1, 2, '600', '3.7'),
])
def test_copilot_checks_actual_contracts_and_net_debit_including_slippage(golden, groups, contracts, loss, slip):
    raw = golden['plan']['spec']
    raw['risk_policy'].update(max_contracts=contracts, max_loss_cash=loss)
    raw['order_policy']['max_adverse_slippage'] = slip
    with pytest.raises(ValueError, match='PAPER_SCOPE_INVALID|QUANTITY_EXCEEDED'):
        vertical(golden, groups=groups)


def test_legacy_qqq_cannot_claim_a_copilot_vertical(golden):
    with pytest.raises(ValueError, match='PAPER_SCOPE_INVALID'):
        vertical(golden, symbol='QQQ', order_id=LEGACY)


def test_legacy_authority_has_no_plan_hash_and_cannot_request_copilot(golden):
    opening = paper(golden, order_id=LEGACY, groups=1, symbol='QQQ')
    target = opening.spec.execution_target
    old = PaperEntryAuthorityQuery(order_id=LEGACY, context=target)
    assert old.model_dump(mode='json') == dict(order_id=LEGACY, context=target.model_dump(mode='json'))
    with pytest.raises(ValueError, match='PAPER_GRANT_SCOPE_CHANGED'):
        PaperEntryAuthorityQuery(order_id=SCHEDULED, context=target)
    with pytest.raises(ValueError, match='PAPER_GRANT_SCOPE_CHANGED'):
        PaperEntryAuthorityQuery(order_id=LEGACY, context=target, plan_hash='f' * 64)


@pytest.mark.asyncio
async def test_copilot_rejects_an_old_or_mismatched_authority_reply(golden):
    scope = paper(golden).scope()
    client = PaperEntryAuthorityClient('http://example.invalid', service_token='synthetic', client=object())
    response = dict(order_id=SCHEDULED, context=scope.context.model_dump(mode='json'), valid_until='2026-10-05T14:30:01Z')
    client._response = AsyncMock(return_value=response)
    for values in ({}, {'plan_hash': '0' * 64}):
        response.update(values)
        with pytest.raises(OptionDomainError, match='PAPER_GRANT_SCOPE_CHANGED'):
            await client.verify(SCHEDULED, scope.context, plan_hash=scope.plan_hash)
    response.update(plan_hash=scope.plan_hash)
    deadline = await client.verify(SCHEDULED, scope.context, plan_hash=scope.plan_hash)
    assert deadline == utc_datetime(response['valid_until'])
    assert client._response.await_args.args[-1]['plan_hash'] == scope.plan_hash
