"""Explicit price changes must retain the original confirmed risk envelope."""
from decimal import Decimal as D
from copy import deepcopy
import pytest
from ati_shared_sdk.common.options.exit_evaluator import ExitState, amend_exit_policy, evaluate_exit, revise_exit_prices
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExitPolicy
from ati_shared_sdk.common.options.protection import ProtectionTighten
from ati_shared_sdk.common.options.trail_mode import OptionTrailMode, TrailDistances
from tests.options.test_workspace_v9 import policy


def revise(old, **changes):
    value=old.model_dump(mode='json');value.update(changes)
    return OptionExitPolicy.model_validate(value)


def test_fixed_stop_can_restore_original_floor_and_change_tp(golden):
    confirmed=policy(golden,'any');old=revise(confirmed,initial_stop_value='1.2')
    next_policy=old.model_dump(mode='json');next_policy['initial_stop_value']=confirmed.initial_stop_value
    next_policy['rule']['leg_prices'][0].update(stop='2.2',take_profit='4.5')
    new=OptionExitPolicy.model_validate(next_policy)
    assert revise_exit_prices(confirmed,old,new,ExitState(D('1.2'),leg_stops={'long600':D('2.8')}))==new
    with pytest.raises(OptionDomainError,match='STOP_LOOSENING_FORBIDDEN'):
        amend_exit_policy(old,new,ExitState(D('1.2')))


@pytest.mark.parametrize('field,value',[('initial_stop_value','0.1'),('long_stop','1.9'),('short_stop','2.6')])
def test_price_revision_cannot_expand_original_risk(golden,field,value):
    p=policy(golden,'any');wire=p.model_dump(mode='json')
    if field=='initial_stop_value':wire[field]=value
    else:wire['rule']['leg_prices'][0 if field=='long_stop' else 1]['stop']=value
    with pytest.raises(OptionDomainError,match='CONFIRMED_RISK_FLOOR'):
        revise_exit_prices(p,p,OptionExitPolicy.model_validate(wire),ExitState(D('1')))


@pytest.mark.parametrize('field,value',[('entry','3.1'),('take_profit','2.5')])
def test_leg_direction_and_cost_reference_are_frozen(golden,field,value):
    p=policy(golden,'any');wire=p.model_dump(mode='json');wire['rule']['leg_prices'][0][field]=value
    with pytest.raises(OptionDomainError,match='EXIT_OBJECT_CHANGED'):
        revise_exit_prices(p,p,OptionExitPolicy.model_validate(wire),ExitState(D('1')))


def test_price_revision_preserves_trailing_checkpoint(golden):
    p=policy(golden,'trailLeg');wire=p.model_dump(mode='json');wire['rule']['leg_prices'][0]['stop']='2.5'
    with pytest.raises(OptionDomainError,match='TRAIL_CHECKPOINT_PROTECTED'):
        revise_exit_prices(p,p,OptionExitPolicy.model_validate(wire),ExitState(D('1'),leg_stops={'long600':D('2.8')}))


def test_revision_cannot_change_deadline_algorithm_or_remove_tp(golden):
    p=policy(golden,'net')
    for change in ({'due_at':'2026-10-09T20:00:00Z'},{'max_exit_slippage':'0.5'},{'take_profit_value':None}):
        with pytest.raises(OptionDomainError,match='EXIT_OBJECT_CHANGED'):
            revise_exit_prices(p,p,revise(p,**change),ExitState(D('1')))


def test_legacy_tighten_wire_does_not_change(golden):
    value={'context':golden['plan']['spec']['execution_target'],'command_id':'tighten_test','expected_version':1,'new_stop_value':'1','reason':'USER'}
    assert ProtectionTighten.model_validate(value).model_dump(mode='json')==value
    assert ProtectionTighten.model_validate({**value,'price_revision':True}).price_revision


@pytest.mark.parametrize('long_side', [True, False])
def test_dynamic_profit_activates_and_ratchets_before_pullback(golden, long_side):
    raw=policy(golden,'trailLeg').model_dump(mode='json')
    raw.update(trailing_distance='1.5',take_profit_value=None,initial_stop_value='-10')
    raw['rule'].update(keep_take_profit=False,trailing_profit_distance='0.25',leg_prices=[
        dict(leg_id='L1',entry='3',stop='2' if long_side else '4',take_profit='4' if long_side else '2')])
    p=OptionExitPolicy.model_validate(raw)
    state=ExitState(D('-10'))
    direction=1 if long_side else -1
    now=utc_datetime(p.due_at).replace(hour=0)
    prices=['4','5','4.75'] if long_side else ['2','1','1.25']
    for price in prices:
        decision=evaluate_exit(p,state,now=now,liquidation_value=str(direction*D(price)),
            actual_entry_signed_premium=None,leg_quotes={'L1':{'bid':price,'ask':price}})
        state=decision.state
        if price!=prices[-1]:assert decision.action=='HOLD'
    assert decision.reason=='TAKE_PROFIT'
    assert decision.state.leg_targets['L1']==D(prices[-1])
    assert decision.state.leg_stops['L1']==D('3.5' if long_side else '2.5')


def test_direct_user_can_adopt_dynamic_rule_without_legacy_price_floor(golden):
    old=policy(golden,'any')
    raw=old.model_dump(mode='json')
    raw.update(initial_stop_value='0.1',trailing_enabled=True,trailing_activation_profit='0',trailing_distance='1.5',
        take_profit_value=None)
    raw['rule'].update(mode='trailLeg',keep_take_profit=False,trailing_profit_distance='0.1')
    new=OptionExitPolicy.model_validate(raw)
    state=ExitState(D('1'))
    with pytest.raises(OptionDomainError,match='EXIT_OBJECT_CHANGED'):
        revise_exit_prices(old,old,new,state,rule_revision=True)
    assert revise_exit_prices(old,old,new,state,user_revision=True,rule_revision=True)==new


def test_trailing_profit_activation_does_not_change_another_legs_stop_distance(golden):
    raw = policy(golden, 'trailLeg').model_dump(mode='json')
    raw.update(trailing_distance='0.7', take_profit_value=None)
    raw['rule']['trailing_profit_distance'] = '0.25'
    p = OptionExitPolicy.model_validate(raw)
    quotes = {'long600': {'bid': '4.2', 'ask': '4.3'}, 'short605': {'bid': '1.4', 'ask': '1.5'}}
    now = utc_datetime(p.due_at).replace(hour=0)
    first = evaluate_exit(p, ExitState(D(p.initial_stop_value)), now=now, liquidation_value='2.7',
                          actual_entry_signed_premium='1.5', leg_quotes=quotes)
    assert first.state.leg_targets == {'long600': D('3.95')}
    assert first.state.leg_stops == {'long600': D('3.5'), 'short605': D('2.2')}
    quotes['short605']['ask'] = '1.9'
    second = evaluate_exit(p, first.state, now=now, liquidation_value='2.3',
                           actual_entry_signed_premium='1.5', leg_quotes=quotes)
    assert second.action == 'HOLD'


def test_short_copilot_trail_keeps_signed_combination_stop_separate(golden):
    raw = policy(golden, 'any').model_dump(mode='json')
    raw.update(initial_stop_value='-6.85', take_profit_value='-3.48')
    raw['rule']['leg_prices'] = [dict(leg_id='put', entry='4.68', stop='6.85', take_profit='3.48')]
    p = OptionExitPolicy.model_validate(raw)
    mode = OptionTrailMode(enabled=True, quote_times={},
                           distances={'put': TrailDistances(stop='0.5', target='0.5', tick='0.01')})
    first = evaluate_exit(p, ExitState(D('-6.85')), now=utc_datetime(p.due_at).replace(hour=0),
                          liquidation_value='-4.68', actual_entry_signed_premium='-4.68',
                          leg_quotes={'put': {'bid': '4.65', 'ask': '4.68'}}, trail_mode=mode)
    assert first.action == 'HOLD'
    assert first.state.leg_stops == {'put': D('5.18')}
    assert first.state.effective_stop == D('-6.85')
    next_quote = evaluate_exit(p, first.state, now=utc_datetime(p.due_at).replace(hour=0),
                               liquidation_value='-5.18', actual_entry_signed_premium='-4.68',
                               leg_quotes={'put': {'bid': '5.16', 'ask': '5.18'}}, trail_mode=mode)
    assert (next_quote.action, next_quote.reason) == ('CLOSE', 'STOP')


def test_legacy_leg_premium_below_confirmed_net_floor_does_not_block_stop(golden):
    p = policy(golden, 'any', initial_stop_value='1.5')
    mode = OptionTrailMode(enabled=False, distances={}, quote_times={})
    state = ExitState(D('1.2'), leg_stops={'long600': D('2'), 'short605': D('1.2')})
    result = evaluate_exit(p, state, now=utc_datetime(p.due_at).replace(hour=0),
                           liquidation_value='1.9', actual_entry_signed_premium='1.5',
                           leg_quotes={'long600': {'bid': '3.1'}, 'short605': {'ask': '1.2'}},
                           trail_mode=mode)
    assert (result.action, result.reason) == ('CLOSE', 'STOP')
    assert result.state.effective_stop == D('1.5')
    assert result.state.leg_stops == state.leg_stops


def test_t07_obeys_initial_stop_before_profit_activation(golden):
    raw = policy(golden, 'trailLeg').model_dump(mode='json')
    raw.update(initial_stop_value='3.72', trailing_distance='0.3', take_profit_value=None)
    raw['rule'].update(trailing_profit_distance='0.2', leg_prices=[
        dict(leg_id='call', entry='4.23', stop='3.72', take_profit='4.78')])
    p = OptionExitPolicy.model_validate(raw)
    state = ExitState(D('3.72'), highwater=D('3.81'), leg_stops={'call': D('3.72')})
    result = evaluate_exit(p, state, now=utc_datetime(p.due_at).replace(hour=0),
                           liquidation_value='3.64', actual_entry_signed_premium='4',
                           leg_quotes={'call': {'bid': '3.64', 'ask': '3.66'}})
    assert (result.action, result.reason) == ('CLOSE', 'STOP')
    assert result.state.leg_targets == {}
