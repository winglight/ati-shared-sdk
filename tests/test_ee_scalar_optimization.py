from copy import deepcopy
import pytest
from ati_shared_sdk.common.ee_scalar_optimization import (
    SCALAR_CONTRACT_VERSION,scalar_contract,validate_scalar_value,verify_scalar_anchor,
)


def binding(semantic='break_even.after_rr'):
    return ['rules',0,'triggerParams','activateAtRR'],dict(contractVersion=SCALAR_CONTRACT_VERSION,
        ruleId='source-be',semantic=semantic,layer='profit',enabled=True)


@pytest.mark.parametrize('value',[0,1,1.5,10])
def test_finite_be_values(value):
    path,anchor=binding();validate_scalar_value(value,scalar_contract(path,anchor))


@pytest.mark.parametrize('value',[True,False,'1.5',None,{},[],float('nan'),float('inf'),-1])
def test_strict_scalar_types(value):
    path,anchor=binding()
    with pytest.raises(ValueError):validate_scalar_value(value,scalar_contract(path,anchor))


def test_source_anchor_is_exact_and_not_index_identity():
    path,anchor=binding();spec={'rules':[dict(ruleId='source-be',semantic='break_even.after_rr',layer='profit',enabled=True,triggerParams={'activateAtRR':'1.2'})]}
    before=deepcopy(spec);verify_scalar_anchor(spec,path,anchor);assert spec==before
    spec['rules'][0]['ruleId']='same-index-other-rule'
    with pytest.raises(ValueError):verify_scalar_anchor(spec,path,anchor)


@pytest.mark.parametrize('path',[
 ['rules',False,'triggerParams','activateAtRR'],['rules',0,'triggerParams','atrPeriod'],
 ['rules',0,'triggerParams','timeframe'],['rules',0,'triggerParams','quantity'],
 ['nodes',0,'config','value'],['rules',-1,'triggerParams','activateAtRR']])
def test_no_numeric_wildcard(path):
    _,anchor=binding()
    with pytest.raises(ValueError):scalar_contract(path,anchor)


def test_nested_metadata_and_typed_reference_bound():
    anchor=dict(contractVersion=SCALAR_CONTRACT_VERSION,ruleId='p',semantic='protection.staged',
        layer='profit',enabled=True,stageId='trend-atr',activationMetric='profit_r',referenceMode='atr',updateOn='on_price_update')
    path=['rules',2,'triggerParams','stages',0,'reference','distance']
    contract=scalar_contract(path,anchor);validate_scalar_value(1.8,contract)
    with pytest.raises(ValueError):validate_scalar_value(0,contract)
    anchor['referenceMode']='percent'
    with pytest.raises(ValueError):scalar_contract(path,anchor)
