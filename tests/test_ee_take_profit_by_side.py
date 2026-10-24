"""Static long/short targets share native entry seeding, evaluation and fills."""
from copy import deepcopy
import json

import pytest

from ati_shared_sdk.common.ee_engine import EEContext,EEPosition,EEMarketSnapshot,evaluate_ee,initialize_ee_entry_protection
from ati_shared_sdk.common.risk_ee_spec import (
    build_strategy_exit_lifecycle_v3_json_schema,get_ee_requirement_materialization_contract,
    ee_requirement_materialization_issue,require_executable_exit_engine_spec,
)
from ati_shared_sdk.common.schemas.strategy_spec import EERuleSpec
from ati_shared_sdk.common.spec_layering import StrategyExitLifecycleV3
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def lifecycle(params=None):
    return {'schemaVersion':'strategy-exit-lifecycle.v3','rules':[
        {'ruleId':'stop','layer':'risk','semantic':'hard_stop.fixed_points',
         'triggerParams':{'mode':'fixed_points','value':200}},
        {'ruleId':'target','layer':'profit','semantic':'take_profit.fixed_points',
         'triggerParams':{'mode':'fixed_points','valueBySide':{'long':40,'short':50}} if params is None else params},
    ]}


@pytest.mark.parametrize('side,sign,distance',[('long',1,40),('short',-1,50)])
def test_entry_seed_and_restored_evaluation_use_actual_fill_side(side,sign,distance):
    spec=compile_strategy_v3_exit(lifecycle(),timeframe='5m')
    context=EEContext(position=EEPosition(symbol='MNQ',side=side,quantity=2,entryPrice=20108.25))
    seeded=initialize_ee_entry_protection(spec,context,atr=5,timeframe='5m')
    target=20108.25+sign*distance
    assert seeded['takeProfit']==target
    restored=EEContext.model_validate_json(context.model_dump_json(by_alias=True))
    assert evaluate_ee(spec,restored,EEMarketSnapshot(price=target-sign*.25,
        isBarClose=True,timeframe='5m',atr=100)).action.type!='EXIT_POSITION'
    decision=evaluate_ee(spec,restored,EEMarketSnapshot(price=target,
        isBarClose=True,timeframe='5m',atr=.01))
    assert decision.action.type=='EXIT_POSITION' and decision.action.target_price==target
    assert decision.explanation['takeProfitPoints']==distance


@pytest.mark.parametrize('side,sign',[('long',1),('short',-1)])
@pytest.mark.parametrize('mode,value,distance',[('fixed_points',40,40),('atr_multiple',3,15)])
def test_existing_scalar_and_entry_atr_targets_are_unchanged(side,sign,mode,value,distance):
    raw=lifecycle({'mode':mode,'value':value})
    raw['rules'][1]['semantic']='take_profit.'+mode
    spec=compile_strategy_v3_exit(raw,timeframe='5m')
    context=EEContext(position=EEPosition(symbol='MNQ',side=side,quantity=1,entryPrice=20108.25))
    assert initialize_ee_entry_protection(spec,context,atr=5,timeframe='5m')['takeProfit']==20108.25+sign*distance
    decision=evaluate_ee(spec,context,EEMarketSnapshot(price=20108.25+sign*distance,
        isBarClose=True,timeframe='5m',atr=50))
    assert decision.action.type=='EXIT_POSITION' and decision.action.target_price==20108.25+sign*distance


def test_decimal_side_values_survive_canonical_v3_roundtrip():
    raw=lifecycle({'mode':'fixed_points','valueBySide':{'long':40.25,'short':50.75}})
    projected=StrategyExitLifecycleV3.model_validate(raw,context={'strict_exit_contract':True})
    spec=compile_strategy_v3_exit(json.loads(projected.model_dump_json(by_alias=True)),timeframe='5m')
    for side,expected in [('long',140.25),('short',49.25)]:
        context=EEContext(position=EEPosition(symbol='MNQ',side=side,quantity=1,entryPrice=100))
        assert initialize_ee_entry_protection(spec,context,timeframe='5m')['takeProfit']==expected


@pytest.mark.parametrize('bad',[
    None,{},[],{'long':40},{'short':50},{'long':40,'short':50,'both':45},
    *[{'long':value,'short':50} for value in (0,-1,True,None,float('nan'),float('inf'),'NaN','Infinity','unknown')],
    *[{'long':40,'short':value} for value in (0,-1,True,None,float('nan'),float('inf'))],
])
def test_invalid_side_map_rejected_at_schema_compile_and_v2(bad):
    params={'mode':'fixed_points','valueBySide':bad};raw=lifecycle(params)
    for operation in (
        lambda:StrategyExitLifecycleV3.model_validate(raw,context={'strict_exit_contract':True}),
        lambda:compile_strategy_v3_exit(raw,timeframe='5m'),
        lambda:EERuleSpec.model_validate({'ruleId':'target','type':'takeProfit','layer':'profit','params':params}),
    ):
        with pytest.raises(ValueError):operation()


@pytest.mark.parametrize('scalar',[None,40])
def test_scalar_presence_and_side_map_are_mutually_exclusive(scalar):
    with pytest.raises(ValueError,match='mutually exclusive'):
        compile_strategy_v3_exit(lifecycle({'mode':'fixed_points','value':scalar,
            'valueBySide':{'long':40,'short':50}}),timeframe='5m')


def test_side_map_cannot_silently_change_an_atr_rule_or_mutated_runtime_context():
    with pytest.raises(ValueError,match='only for take_profit.fixed_points'):
        EERuleSpec.model_validate({'ruleId':'target','layer':'profit','type':'takeProfit',
            'params':{'mode':'atr_multiple','value':2,'valueBySide':{'long':40,'short':50}}})
    spec=compile_strategy_v3_exit(lifecycle(),timeframe='5m')
    spec.strategy_ee_spec.layers.profit[0].params['valueBySide']['short']=True
    context=EEContext(position=EEPosition(symbol='MNQ',side='long',quantity=1,entryPrice=20000))
    before=context.model_dump()
    with pytest.raises(ValueError):require_executable_exit_engine_spec(spec)
    with pytest.raises(ValueError):evaluate_ee(spec,context,EEMarketSnapshot(price=20000))
    assert context.model_dump()==before


def test_catalog_prompt_schema_materialization_and_serialization_share_contract():
    import jsonschema
    schema=build_strategy_exit_lifecycle_v3_json_schema()
    raw=lifecycle()
    for rule in raw['rules']:rule['enabled']=True
    jsonschema.validate(raw,schema)
    invalid=deepcopy(raw);invalid['rules'][1]['triggerParams']['value']=40
    with pytest.raises(jsonschema.ValidationError):jsonschema.validate(invalid,schema)
    contract=get_ee_requirement_materialization_contract()['staticRuleContracts']['take_profit.fixed_points']
    assert contract['valueAlternatives']==['value','valueBySide']
    assert ee_requirement_materialization_issue('take_profit.fixed_points',raw['rules'][1]['triggerParams'],[]) is None
    assert ee_requirement_materialization_issue('take_profit.fixed_points',invalid['rules'][1]['triggerParams'],[])
    projected=StrategyExitLifecycleV3.model_validate(raw,context={'strict_exit_contract':True})
    compiled=compile_strategy_v3_exit(json.loads(projected.model_dump_json(by_alias=True)),timeframe='5m')
    assert compiled.strategy_ee_spec.layers.profit[0].params['valueBySide']=={'long':40,'short':50}


@pytest.mark.parametrize('side,sign,distance',[('long',1,40),('short',-1,50)])
def test_real_prepared_replay_anchors_to_gap_and_slipped_fill(side,sign,distance):
    from test_prepared_historical_replay import fixture,run
    args=fixture('reverse')
    args['workflow']['runtimeSpecs']['eeSpec']=lifecycle()
    decision=next(n for n in args['workflow']['nodes'] if n['type']=='decision.signal_rule_engine')
    decision['config'].update(direction='long_short',entryRules=[{
        'id':'one-entry','side':side,'left':{'type':'bar','field':'close'},'operator':'gt',
        'right':{'type':'bar','field':'open'}}])
    # Only the initial signal is eligible. Its next-bar fill gaps away from the
    # signal reference and receives actual shared execution slippage.
    for row in args['bars'][1:]:row.update(open=108.,high=109.,low=107.,close=108.)
    args['bars'][2].update(high=160.,low=40.)
    args['execution'].update(slippageModel={'type':'fixed_ticks','ticks':3,'tickSize':.01})
    result=run(args)
    assert result['roundCount']==1
    trade=result['trades'][0]
    assert trade['entryPrice']==pytest.approx(108+sign*.03)
    assert trade['exitReason']=='take_profit'
    # The native resting limit fills at its target; market entry slippage is
    # already present in that target rather than subtracted a second time.
    assert trade['exitPrice']==pytest.approx(trade['entryPrice']+sign*distance)
