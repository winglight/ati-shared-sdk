from datetime import datetime,timezone
from decimal import Decimal
from types import SimpleNamespace as N

from ati_shared_sdk.common.options.models import OptionExecutionSpec,Fill,FeeRevision
from ati_shared_sdk.common.options.profit_gate import gated_stop
from ati_shared_sdk.common.options.exit_evaluator import ExitState,tighten_stop,evaluate_exit


def fixture(golden):
    raw=golden['plan']['spec']
    raw['exit_policy'].update(rule=None,trailing_enabled=False,trailing_distance=None,trailing_activation_profit=None,
        profit_gate=dict(activation_profit_cash_per_group='20',retained_profit_cash_per_group='0',
            closing_fee_bound_cash_per_group='2',exit_slippage_bound_cash_per_group='1'))
    spec=OptionExecutionSpec.model_validate(raw)
    fills=[Fill.model_validate(f) for f in golden['fills'] if f['order_group_id']=='group_spy_open']
    ids={f.fill_id for f in fills}
    fees=[FeeRevision.model_validate(f) for f in golden['fees'] if f['fill_id'] in ids]
    return spec,N(opening_fills=fills,opening_fee_revisions=fees)


def test_actual_fills_and_final_fees_gate_a_monotone_cash_cost_floor(golden):
    spec,orders=fixture(golden);policy=spec.exit_policy
    assert gated_stop(spec,policy,orders,'1.5','1.3')==(None,None) # net profit 15.7 < 20 USD/group
    stop,reason=gated_stop(spec,policy,orders,'1.6','1.3')
    assert reason is None and stop==Decimal('1.343') # actual 1.30 fees/group + 2 close + 1 slippage
    state=tighten_stop(ExitState(Decimal(policy.initial_stop_value)),str(stop))
    # A lower subsequent quote cannot lower the persisted floor or repeat the
    # activation requirement before enforcing it.
    assert gated_stop(spec,policy,orders,'1.34','1.3')==(None,None)
    decision=evaluate_exit(policy,state,now=datetime(2026,10,5,14,1,tzinfo=timezone.utc),
        liquidation_value='1.34',actual_entry_signed_premium='1.3')
    assert decision.action=='CLOSE' and decision.reason=='STOP' and decision.state.effective_stop==stop
    changed=orders.opening_fee_revisions[0].model_copy(update={'revision':2,'fee_cash':'3.3'})
    revised=N(opening_fills=orders.opening_fills,opening_fee_revisions=[changed,*orders.opening_fee_revisions[1:]])
    assert gated_stop(spec,policy,revised,'1.8','1.3')[0]==Decimal('1.353')


def test_unknown_provisional_or_unmatched_facts_never_claim_breakeven(golden):
    spec,orders=fixture(golden)
    assert gated_stop(spec,spec.exit_policy,orders,'2',None)[1]=='ENTRY_PREMIUM_UNKNOWN'
    for fees in ([],[orders.opening_fee_revisions[0].model_copy(update={'status':'PROVISIONAL'}),orders.opening_fee_revisions[1]]):
        assert gated_stop(spec,spec.exit_policy,N(opening_fills=orders.opening_fills,opening_fee_revisions=fees),'2','1.3')[1]=='PROFIT_GATE_FINAL_FEES_REQUIRED'
    orders.opening_fills[0]=orders.opening_fills[0].model_copy(update={'contracts':1})
    assert gated_stop(spec,spec.exit_policy,orders,'2','1.3')[1]=='PROFIT_GATE_MATCHED_FILLS_REQUIRED'


def test_stage_threshold_and_quantity_must_keep_a_protected_group(golden):
    import pytest
    from pydantic import ValidationError
    spec,orders=fixture(golden)
    wire=spec.model_dump(mode='json')
    gate=wire['exit_policy']['profit_gate']
    gate.update(stage_close_groups=1,stage_profit_cash_per_group='50')
    staged=OptionExecutionSpec.model_validate(wire)
    # Higher stage profit is distinct from the earlier stop activation.
    assert gated_stop(staged,staged.exit_policy,orders,'1.6','1.3')[0] is not None
    assert gated_stop(staged,staged.exit_policy,orders,'1.6','1.3',activation='50')[0] is None
    assert gated_stop(staged,staged.exit_policy,orders,'2','1.3',activation='50')[0] is not None
    for changed in ({'stage_close_groups':2},{'stage_profit_cash_per_group':'10'},
            {'stage_profit_cash_per_group':None}):
        value={**wire,'exit_policy':{**wire['exit_policy'],'profit_gate':{**gate,**changed}}}
        with pytest.raises((ValidationError,ValueError)):
            OptionExecutionSpec.model_validate(value)


def test_active_profit_gate_cannot_be_removed_or_redefined(golden):
    import pytest
    from ati_shared_sdk.common.options.exit_evaluator import amend_exit_policy
    from ati_shared_sdk.common.options.errors import OptionDomainError
    spec,_=fixture(golden)
    state=ExitState(Decimal(spec.exit_policy.initial_stop_value))
    assert amend_exit_policy(spec.exit_policy,spec.exit_policy,state)==spec.exit_policy
    changed=spec.exit_policy.model_copy(update={'profit_gate':None})
    with pytest.raises(OptionDomainError,match='EXIT_OBJECT_CHANGED'):
        amend_exit_policy(spec.exit_policy,changed,state)
