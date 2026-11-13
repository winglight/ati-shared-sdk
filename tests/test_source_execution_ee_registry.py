from copy import deepcopy
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.source_execution_contract import (
    SourceExecutionContract, SOURCE_HASH, SOURCE_CODE_HASH, SOURCE_EE_SEMANTIC,
    build_source_execution_ee_rule,
)
from ati_shared_sdk.common.risk_ee_spec import (
    get_ee_rule_registry, require_executable_exit_engine_spec,
    require_executable_ee_rule, ee_requirement_materialization_issue,
    build_strategy_exit_lifecycle_v3_json_schema, _validate_supported_ee_rules,
)
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
from ati_shared_sdk.common.spec_layering import StrategyExitLifecycleV3
from ati_shared_sdk.common.ee_engine import evaluate_ee
from ati_shared_sdk.common.node_semantics_registry import EE_RULE_SEMANTICS


def rule(instrument='future.MNQ'):
    contract=SourceExecutionContract(sourceHash=SOURCE_HASH,sourceCodeHash=SOURCE_CODE_HASH,instrumentId=instrument)
    return build_source_execution_ee_rule(contract)


def document(r=None):
    return {'schemaVersion':'strategy-exit-lifecycle.v3','rules':[r or rule()]}


@pytest.mark.parametrize('instrument',['future.MNQ','future.NQ'])
def test_source_registered_compiles_exactly_and_never_runs_generic(instrument):
    r=rule(instrument); raw=document(r)
    spec=compile_strategy_v3_exit(raw,timeframe='5m')
    assert get_ee_rule_registry()[SOURCE_EE_SEMANTIC]=={'layer':'state','type':'sourceExecution'}
    assert len(spec.strategy_ee_spec.layers.state)==1
    marker=spec.strategy_ee_spec.layers.state[0]
    assert marker.params==r['triggerParams'] and marker.type=='sourceExecution'
    assert not spec.strategy_ee_spec.layers.profit and not spec.strategy_ee_spec.layers.risk
    assert require_executable_exit_engine_spec(spec) is spec
    issues=[];_validate_supported_ee_rules([marker],issues);assert issues==[]
    context=SimpleNamespace(touched=False)
    with pytest.raises(ValueError,match='source_execution_owner_required'):evaluate_ee(spec,context,None)
    assert context.__dict__=={'touched':False}
    assert ee_requirement_materialization_issue(SOURCE_EE_SEMANTIC,r['triggerParams'],[]) is None
    assert EE_RULE_SEMANTICS[SOURCE_EE_SEMANTIC].shared_semantics.endswith('source_execution_contract.py')


@pytest.mark.parametrize('mutation',[
    lambda r:r.update(layer='risk'),
    lambda r:r['triggerParams'].update(contractHash='0'*64),
    lambda r:r['triggerParams'].update(sourceHash='0'*64),
    lambda r:r['triggerParams'].update(sourceCodeHash='0'*64),
    lambda r:r['triggerParams'].update(instrumentId='future.ES'),
    lambda r:r['triggerParams'].update(instrumentId='future.NQ'),
    lambda r:r['triggerParams'].update(schemaVersion='unknown'),
    lambda r:r['triggerParams'].update(genericStop=1),
    lambda r:r['triggerParams'].pop('sourceHash'),
])
def test_malformed_source_rejected_even_non_strict_preview(mutation):
    r=rule();mutation(r)
    with pytest.raises(ValueError):StrategyExitLifecycleV3.model_validate(document(r))
    with pytest.raises(ValueError):compile_strategy_v3_exit(document(r),timeframe='5m')


def test_source_and_generic_are_exclusive_at_v3_and_direct_v2_boundary():
    generic={'ruleId':'generic','layer':'risk','semantic':'hard_stop.fixed_points','enabled':True,'triggerParams':{'mode':'fixed_points','value':40}}
    raw=document();raw['rules'].append(generic)
    with pytest.raises(ValueError,match='exclusive'):StrategyExitLifecycleV3.model_validate(raw)
    spec=compile_strategy_v3_exit(document(),timeframe='5m')
    legacy=compile_strategy_v3_exit(document(generic),timeframe='5m')
    spec.strategy_ee_spec.layers.risk.extend(legacy.strategy_ee_spec.layers.risk)
    with pytest.raises(ValueError,match='exclusive'):require_executable_exit_engine_spec(spec)
    with pytest.raises(ValueError,match='source_execution_owner_required'):evaluate_ee(spec,None,None)


def test_disabled_marker_is_not_empty_rule_escape_hatch():
    r=rule();r['enabled']=False
    with pytest.raises(ValueError,match='at least one enabled'):compile_strategy_v3_exit(document(r),timeframe='5m')
    with pytest.raises(ValueError,match='at least one enabled'):compile_strategy_v3_exit({'schemaVersion':'strategy-exit-lifecycle.v3','rules':[]},timeframe='5m')


def test_mutated_v2_marker_cannot_fallthrough_to_no_action():
    spec=compile_strategy_v3_exit(document(),timeframe='5m')
    spec.strategy_ee_spec.layers.state[0].params={}
    with pytest.raises(ValueError):require_executable_exit_engine_spec(spec)
    with pytest.raises(ValueError,match='source_execution_owner_required'):evaluate_ee(spec,None,None)


def test_materialization_and_schema_require_exact_binding():
    assert ee_requirement_materialization_issue(SOURCE_EE_SEMANTIC,{},[]) is not None
    assert ee_requirement_materialization_issue(SOURCE_EE_SEMANTIC,rule()['triggerParams'],[{'producerRequirementId':'x'}]) is not None
    rules=build_strategy_exit_lifecycle_v3_json_schema()['properties']['rules']['items']
    schema=next(x['then']['properties']['triggerParams'] for x in rules['allOf'] if x['if']['properties']['semantic']['const']==SOURCE_EE_SEMANTIC)
    assert schema['additionalProperties'] is False
    assert set(schema['required'])==set(rule()['triggerParams'])
    assert schema['properties']['schemaVersion']['const']=='pine-ema-reclaim.v1'


@pytest.mark.parametrize('kind',[' sourceExecution ',' SOURCE_EXECUTION ','sourceExecution'])
def test_direct_v2_type_normalization_still_requires_owner(kind):
    spec=compile_strategy_v3_exit(document(),timeframe='5m')
    spec.strategy_ee_spec.layers.state[0].type=kind
    require_executable_exit_engine_spec(spec)
    with pytest.raises(ValueError,match='source_execution_owner_required'):evaluate_ee(spec,None,None)
    spec.strategy_ee_spec.layers.state[0].params={}
    with pytest.raises(ValueError,match='source_execution_owner_required'):evaluate_ee(spec,None,None)


def test_effective_runtime_roundtrip_preserves_source_contract():
    from ati_shared_sdk.common.strategy_v3_runtime import strategy_v3_from_effective_runtime
    spec=compile_strategy_v3_exit(document(),timeframe='5m')
    result=strategy_v3_from_effective_runtime({'rules':{}},spec.model_dump(by_alias=True),timeframe='5m')
    assert result['eeSpec']==document()
