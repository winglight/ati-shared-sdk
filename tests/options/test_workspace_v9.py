from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace as N
import pytest
from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExitPolicy,OptionExecutionSpec,OptionValuationScenario,LegacyPlanVersion as PlanVersion
from ati_shared_sdk.common.options.exit_evaluator import ExitState,evaluate_exit,amend_exit_policy
from ati_shared_sdk.common.options.schedule import entry_window,within_entry_window,automatic_day_eligible
from ati_shared_sdk.common.options.workspace_pricing import workspace_prices
from tests.options.test_model_pricing import original_legs,inputs_for

NOW=utc_datetime('2026-10-05T14:00:00Z')

def policy(golden,mode,**kw):
    p=deepcopy(golden['plan']['spec']['exit_policy'])
    p.update(trailing_enabled=mode.startswith('trail'),trailing_activation_profit='0' if mode.startswith('trail') else None,
        trailing_distance='0.3' if mode.startswith('trail') else None,
        rule=dict(mode=mode,leg_prices=[dict(leg_id='long600',entry='3',stop='2',take_profit='4'),
            dict(leg_id='short605',entry='1.5',stop='2.5',take_profit='1')],underlying_direction='UP' if mode=='trailSpot' else None,
            underlying_stop='595' if mode=='trailSpot' else None,keep_take_profit=False))
    p.update(kw)
    return OptionExitPolicy.model_validate(p)

def evaluate(p,state=None,**kw):
    args=dict(now=NOW,liquidation_value='1.5',actual_entry_signed_premium='1.3',leg_quotes=dict(long600=dict(bid='3',ask='3.1'),short605=dict(bid='1.4',ask='1.5')),underlying_price='600')
    args.update(kw)
    return evaluate_exit(p,state or ExitState(D('1')),**args)

@pytest.mark.parametrize('mode',['net','any','trailNet','trailLeg','trailSpot'])
def test_deadline_and_missing_quotes_never_advance_a_ratchet(golden,mode):
    p=policy(golden,mode)
    missing=evaluate(p,liquidation_value=None)
    assert missing.action=='RECONCILE' and missing.state==ExitState(D('1'))
    due=evaluate(p,now=utc_datetime(p.due_at),liquidation_value=None)
    assert due.action=='CLOSE' and due.reason=='DUE_AT'

@pytest.mark.parametrize('leg,field,value,reason',[('long600','bid','1.9','STOP'),('long600','bid','4.1','TAKE_PROFIT'),('short605','ask','2.6','STOP'),('short605','ask','0.9','TAKE_PROFIT')])
def test_any_leg_uses_executable_side_and_closes_whole_combo(golden,leg,field,value,reason):
    q=dict(long600=dict(bid='3',ask='3.1'),short605=dict(bid='1.4',ask='1.5'));q[leg][field]=value
    result=evaluate(policy(golden,'any'),leg_quotes=q)
    assert (result.action,result.reason)==('CLOSE',reason)

def test_long_and_short_leg_ratchets_are_monotone_across_restart(golden):
    p=policy(golden,'trailLeg');first=evaluate(p)
    assert first.state.leg_stops==dict(long600=D('2.7'),short605=D('1.8'))
    # Serialize/recover the checkpoints exactly as durable Risk does.
    recovered=ExitState(first.state.effective_stop,first.state.highwater,True,{k:D(str(v)) for k,v in first.state.leg_stops.items()})
    retrace=evaluate(p,recovered,leg_quotes=dict(long600=dict(bid='2.8',ask='3'),short605=dict(bid='1.6',ask='1.7')))
    assert retrace.action=='HOLD' and retrace.state.leg_stops==first.state.leg_stops
    breach=evaluate(p,retrace.state,leg_quotes=dict(long600=dict(bid='2.69',ask='3'),short605=dict(bid='1.6',ask='1.7')))
    assert breach.reason=='STOP'

@pytest.mark.parametrize('direction,initial,first,retrace,hit,stop',[('UP','595','600','599.8','599.6','599.7'),('DOWN','605','600','600.2','600.4','600.3')])
def test_underlying_explicit_direction_and_nonloosening(golden,direction,initial,first,retrace,hit,stop):
    p=policy(golden,'trailSpot');wire=p.model_dump(mode='json');wire['rule'].update(underlying_direction=direction,underlying_stop=initial);p=OptionExitPolicy.model_validate(wire)
    state=evaluate(p,underlying_price=first).state
    assert state.underlying_stop==D(stop)
    again=evaluate(p,state,underlying_price=retrace)
    assert again.action=='HOLD' and again.state.underlying_stop==D(stop)
    assert evaluate(p,again.state,underlying_price=hit).reason=='STOP'
    missing=evaluate(p,again.state,underlying_price=None)
    assert missing.action=='RECONCILE' and missing.state.underlying_stop==D(stop)
    assert evaluate(p,again.state,underlying_price=None,liquidation_value='0.9').reason=='STOP'

def test_trail_starts_on_first_quote_and_tp_is_explicit(golden):
    p=policy(golden,'trailNet');result=evaluate(p,liquidation_value='2')
    assert result.action=='HOLD' and result.state.effective_stop==D('1.7') and result.state.trailing_active
    wire=p.model_dump(mode='json');wire['rule']['keep_take_profit']=True
    assert evaluate(OptionExitPolicy.model_validate(wire),liquidation_value='2').reason=='TAKE_PROFIT'

def test_amendments_cannot_change_object_or_loosen_distance(golden):
    old=policy(golden,'trailLeg');state=evaluate(old).state
    with pytest.raises(OptionDomainError,match='EXIT_OBJECT_CHANGED'):amend_exit_policy(old,policy(golden,'trailSpot'),state)
    wire=old.model_dump(mode='json');wire['trailing_distance']='0.4'
    with pytest.raises(OptionDomainError,match='STOP_LOOSENING_FORBIDDEN'):amend_exit_policy(old,OptionExitPolicy.model_validate(wire),state)
    wire['trailing_distance']='0.2';wire['rule']['leg_prices'][0]['stop']='2.7';wire['rule']['leg_prices'][1]['stop']='1.8'
    assert amend_exit_policy(old,OptionExitPolicy.model_validate(wire),state).trailing_distance=='0.2'

def test_new_extensions_do_not_change_old_confirmed_hashes(golden):
    plan=PlanVersion.model_validate(golden['plan'])
    assert plan.model_dump(mode='json')==golden['plan']
    assert content_hash('LegacyPlanVersion',plan.model_dump(mode='json'))==golden['plan']['content_hash']

def daily():
    return N(entry_policy=N(schedule=N(valid_from='2026-10-30',valid_to='2026-11-05',entry_start='09:30',entry_end='10:30'),mode='DAILY_FIRST_APPROVED'),exit_policy=N(due_at='2026-11-05T20:45:00Z'),confirmation=N(confirmed_at='2026-10-30T13:31:00Z'))

def test_multi_day_timezone_dst_and_late_confirmation():
    spec=daily()
    assert entry_window(spec,'2026-10-30')==(utc_datetime('2026-10-30T13:30:00Z'),utc_datetime('2026-10-30T14:30:00Z'))
    assert entry_window(spec,'2026-11-02')==(utc_datetime('2026-11-02T14:30:00Z'),utc_datetime('2026-11-02T15:30:00Z'))
    assert not automatic_day_eligible(spec,'2026-10-30',utc_datetime('2026-10-30T13:31:00Z'))
    assert automatic_day_eligible(spec,'2026-11-02',utc_datetime('2026-11-02T14:00:00Z'))
    assert not within_entry_window(spec,utc_datetime('2026-11-06T15:00:00Z'))
    assert within_entry_window(spec,utc_datetime('2026-11-02T15:00:00Z'))

@pytest.mark.parametrize('algorithm',['quote','current','trigger','target'])
def test_all_four_pricing_methods_and_b_have_real_model_evidence(algorithm):
    legs=original_legs();inputs=inputs_for(legs)
    scenario=OptionValuationScenario(algorithm=algorithm,opinion_enabled=True,path='up',entry_spot='600',stop_spot='598',target_spot='603',iv_shift_points='0',target_profit_cash='10',entry_at='2026-10-05T14:00:00Z',target_at='2026-10-08T14:00:00Z')
    quotes=[N(contract_id=l.contract.contract_id,bid='3' if l.ratio>0 else '1',ask='3.1' if l.ratio>0 else '1.1',model_dump=lambda **kw:{}) for l in legs]
    result=workspace_prices(legs,[N(leg_id=l.leg_id,min_tick='0.01') for l in legs],quotes,scenario,groups=2,buffer='0.03',fee_cash='4',model_inputs=inputs)
    assert all(D(l['a_price'])>0 and D(l['b']['model_price'])>0 and l['model_valuations'] for l in result)
    assert all(set(l['scenario_values'])=={'entry_at','target_at','entry','target','stress'} for l in result)
    assert all(l['scenario_values']['target_at']==scenario.target_at for l in result)
    assert all(D(l['scenario_values']['target'])>D(l['scenario_values']['stress']) for l in result)
    if algorithm=='quote':assert [l['a_price'] for l in result]==['3.13','0.97']
    assert all(l['reference']['entry']==l['a_price'] for l in result)

def test_conditional_algorithms_require_user_opinion():
    with pytest.raises(ValueError,match='OPINION_REQUIRED'):
        OptionValuationScenario(algorithm='target',opinion_enabled=False,path='none',entry_spot='0',stop_spot='0',target_spot='0',iv_shift_points='0',target_profit_cash='10',entry_at=None,target_at=None)


def test_nested_model_revalidation_preserves_legacy_wire(golden):
    from ati_shared_sdk.common.options.protection import ProtectionDetails
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    # Frozen models are revalidated when inserted into another Pydantic envelope.
    assert OptionExecutionSpec.model_validate(spec).model_dump(mode='json')==golden['plan']['spec']
    PlanVersion.model_validate(PlanVersion.model_validate(golden['plan']))


def test_leg_direction_remains_stable_after_stop_passes_entry(golden):
    old=policy(golden,'trailLeg')
    wire=old.model_dump(mode='json');wire['rule']['leg_prices'][0]['stop']='3.3';wire['rule']['leg_prices'][1]['stop']='1.3'
    p=amend_exit_policy(old,OptionExitPolicy.model_validate(wire),ExitState(D('1'),leg_stops=dict(long600=D('3.2'),short605=D('1.4'))))
    held=evaluate(p,leg_quotes=dict(long600=dict(bid='3.8',ask='3.9'),short605=dict(bid='0.9',ask='1')))
    assert held.state.leg_stops==dict(long600=D('3.5'),short605=D('1.3'))
    assert evaluate(p,held.state,leg_quotes=dict(long600=dict(bid='3.4',ask='3.9'),short605=dict(bid='0.9',ask='1'))).reason=='STOP'


def test_protective_underlying_rejects_other_scope_stale_and_delayed(golden):
    from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot,protective_underlying_price
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    wire=dict(context=spec.execution_target.model_dump(mode='json'),underlying='SPY',bid='599.9',ask='600.1',last='900',as_of='2026-10-05T14:00:00Z',observed_at='2026-10-05T14:00:00Z',source=spec.execution_target.broker+':native_stock_market',feed='SIP',price_quality='CURRENT',quote_time_basis='PROVIDER_QUOTE',bid_size='20',ask_size='30')
    market=N(quotes=[N(as_of=wire['as_of'])])
    assert protective_underlying_price(UnderlyingSnapshot.model_validate(wire),spec,market,NOW)=='600'
    legacy = UnderlyingSnapshot.model_validate(wire).model_dump(mode='json')
    legacy.pop('price_quality')
    assert UnderlyingSnapshot.model_validate(legacy).model_dump(mode='json') == legacy
    assert protective_underlying_price(UnderlyingSnapshot.model_validate({**wire,'feed':'new-provider-feed'}),spec,market,NOW)=='600'
    for updates,code in [({'price_quality':None},'UNDERLYING_QUOTE_UNAVAILABLE'),({'price_quality':'DELAYED'},'UNDERLYING_QUOTE_UNAVAILABLE'),({'feed':'DELAYED'},'UNDERLYING_QUOTE_UNAVAILABLE'),({'feed':'UNKNOWN'},'UNDERLYING_QUOTE_UNAVAILABLE'),({'feed':'IBKR_FROZEN'},'UNDERLYING_QUOTE_UNAVAILABLE'),({'as_of':'2026-10-05T13:59:00Z'},'UNDERLYING_QUOTE_STALE'),({'bid_size':'0'},'UNDERLYING_QUOTE_UNAVAILABLE'),({'underlying':'QQQ'},'PROTECTION_SCOPE_CONFLICT')]:
        with pytest.raises(OptionDomainError,match=code):protective_underlying_price(UnderlyingSnapshot.model_validate({**wire,**updates}),spec,market,NOW)


def test_opinion_requires_qualified_model_even_with_quote_algorithm():
    legs=original_legs()
    scenario=OptionValuationScenario(algorithm='quote',opinion_enabled=True,path='none',entry_spot='600',stop_spot='598',target_spot='603',iv_shift_points='0',target_profit_cash='0',entry_at='2026-10-05T14:00:00Z',target_at='2026-10-08T14:00:00Z')
    quotes=[N(contract_id=l.contract.contract_id,bid='3',ask='3.1',model_dump=lambda **kw:{}) for l in legs]
    with pytest.raises(OptionDomainError,match='User scenarios require qualified'):
        workspace_prices(legs,[N(leg_id=l.leg_id,min_tick='0.01') for l in legs],quotes,scenario,groups=1,buffer='0.03',fee_cash='4')


@pytest.mark.parametrize('kind', ['missing', 'crossed', 'absent'])
def test_model_only_reference_preserves_missing_quotes_and_strict_default(kind):
    legs=original_legs(); model=inputs_for(legs); before=model.model_dump(mode='json')
    quotes=[] if kind=='absent' else [N(contract_id=l.contract.contract_id,
        bid=None if kind=='missing' else '4',ask=None if kind=='missing' else '3',
        model_dump=lambda **kw:dict(bid=None,ask=None)) for l in legs]
    bindings=[N(leg_id=l.leg_id,min_tick='0.01') for l in legs]
    scenario=N(algorithm='quote',opinion_enabled=False,iv_shift_points='0')
    with pytest.raises(OptionDomainError,match='QUOTE_MISSING'):
        workspace_prices(legs,bindings,quotes,scenario,groups=1,buffer='0',fee_cash='0',model_inputs=model)
    result=workspace_prices(legs,bindings,quotes,scenario,groups=1,buffer='0',fee_cash='0',model_inputs=model,allow_partial_quotes=True)
    assert all(l['a_price'] is None and l['reference'] is None for l in result)
    assert all(l['b_reference']['entry']==l['b']['model_price'] and D(l['b']['model_price'])>0 for l in result)
    assert all(l['b']['reason_codes']==['OPTION_SPREAD_UNAVAILABLE'] for l in result)
    assert all(v['convergence']=='CONVERGED' for l in result for v in l['model_valuations'].values())
    assert all(l['a'] is None for l in result) if kind=='absent' else all(l['a']['bid'] is None for l in result)
    assert model.model_dump(mode='json')==before


def test_partial_research_does_not_make_up_a_model_or_quote():
    legs=original_legs(); scenario=N(algorithm='quote',opinion_enabled=False,iv_shift_points='0')
    layers=workspace_prices(legs,[N(leg_id=l.leg_id,min_tick='0.01') for l in legs],[],scenario,
        groups=1,buffer='0',fee_cash='0',allow_partial_quotes=True)
    assert all(l['reference'] is None and l['b_reference'] is None for l in layers)


@pytest.mark.parametrize('timeframe,days,allowed', [('1Hour',30,True),('1Day',365,True),('1Min',2,False),('1Hour',32,False),('1Day',371,False)])
def test_underlying_timeframe_bounds_are_explicit(golden,timeframe,days,allowed):
    from datetime import timedelta
    from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryQuery
    wire=dict(context=golden['plan']['spec']['execution_target'],underlying='SPY',timeframe=timeframe,
        time_from='2026-10-05T14:00:00Z',time_to=(NOW+timedelta(days=days)).isoformat().replace('+00:00','Z'))
    if allowed: assert UnderlyingHistoryQuery(**wire).timeframe==timeframe
    else:
        with pytest.raises((OptionDomainError,ValueError),match='UNDERLYING_WINDOW_INVALID'):UnderlyingHistoryQuery(**wire)
