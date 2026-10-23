"""Explicit price changes must retain the original confirmed risk envelope."""
from decimal import Decimal as D
from copy import deepcopy
import pytest
from ati_shared_sdk.common.options.exit_evaluator import ExitState, amend_exit_policy, revise_exit_prices
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExitPolicy
from ati_shared_sdk.common.options.protection import ProtectionTighten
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
