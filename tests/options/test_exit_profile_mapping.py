from copy import deepcopy
from decimal import Decimal

import pytest

from ati_shared_sdk.common.options.exit_evaluator import ExitState, evaluate_exit
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionExitPolicy
from ati_shared_sdk.common.options.plan_profiles import configure_exit_profile, profile_pin
from tests.options.test_workspace_v9 import policy


def test_selected_per_leg_profile_still_triggers_on_the_leg_after_configuration(golden):
    configured=OptionExitPolicy.model_validate(configure_exit_profile(policy(golden,'any').model_dump(mode='json'),'T09'))
    decision=evaluate_exit(configured,ExitState(Decimal('1')),now=utc_datetime('2026-10-05T14:00:00Z'),
        liquidation_value='1.5',actual_entry_signed_premium='1.3',
        leg_quotes=dict(long600=dict(bid='1.9',ask='2'),short605=dict(bid='1.4',ask='1.5')),underlying_price='600')
    assert (decision.action,decision.reason)==('CLOSE','STOP')


@pytest.mark.parametrize('mode',['trailNet','trailLeg','trailSpot'])
def test_selected_trailing_profile_keeps_its_exact_reference_object(golden,mode):
    original=policy(golden,mode).model_dump(mode='json')
    configured=configure_exit_profile(original,'T07')
    assert configured==original and configured is not original
    assert configured['rule'] is not original['rule']


def test_t09_pin_cannot_be_attached_to_a_contradictory_trailing_plan(golden):
    raw=deepcopy(golden['plan']['spec'])
    raw['plan_profile']='T09'
    raw['template_pins']=[profile_pin('T09')]
    raw['exit_policy'].update(trailing_enabled=True,trailing_activation_profit='0',trailing_distance='0.3')
    with pytest.raises(ValueError,match='EXIT_PROFILE_RULE_CONFLICT'):
        OptionExecutionSpec.model_validate(raw)
