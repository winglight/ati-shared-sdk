import copy
import json
from pathlib import Path
import pytest
from ati_shared_sdk.common import runtime_parity as current
from ati_shared_sdk.common.runtime_parity_validation_index import validate_cost_bindings, validate_intent_uniqueness

# The unchanged in-memory branch is the compatibility oracle. Force its
# threshold only around reference validation, then restore the real default.
class _OriginalModel:
    @staticmethod
    def model_validate(raw):
        prior=current.INDEX_THRESHOLD
        try:
            current.INDEX_THRESHOLD=10**100
            return current.RuntimeParityShadowInputV1.model_validate(raw)
        finally:
            current.INDEX_THRESHOLD=prior

class baseline:
    RuntimeParityShadowInputV1=_OriginalModel



def envelope(n):
    raw=json.loads((Path(__file__).parent/'fixtures'/'parity-validation-shadow.json').read_text())
    original=raw['orderIntents'][0]
    raw['orderIntents']=[]
    for i in range(n):
        row=copy.deepcopy(original)
        for key in ['intentId','commandId','clientOrderId','strategyIntentId']:row[key]+=f'-{i}'
        raw['orderIntents'].append(row)
    return raw


@pytest.mark.parametrize('n',[0,1,256,257,1000])
def test_complete_model_equality(n):
    raw=envelope(n)
    assert current.RuntimeParityShadowInputV1.model_validate(raw).model_dump()==baseline.RuntimeParityShadowInputV1.model_validate(raw).model_dump()


@pytest.mark.parametrize('field',['intentId','commandId','clientOrderId','strategyIntentId','effectiveRuntimePlanHash'])
def test_equal_errors(field):
    raw=envelope(300)
    raw['orderIntents'][-1][field]=raw['orderIntents'][0][field] if field!='effectiveRuntimePlanHash' else 'f'*64
    with pytest.raises(Exception) as old:baseline.RuntimeParityShadowInputV1.model_validate(raw)
    with pytest.raises(type(old.value)) as new:current.RuntimeParityShadowInputV1.model_validate(raw)
    assert str(new.value)==str(old.value)


def observations(raw):
    out=[]
    for intent in raw['orderIntents']:
        out.append(dict(schemaVersion='runtime-fill-cost-observation.v1',commandId=intent['commandId'],clientOrderId=intent['clientOrderId'],instrumentId=intent['instrumentId'],costProfileId='cost:default:v1',fillOrdinal=0,side=intent['side'],quantityDecimal=intent['quantityDecimal'],referencePriceDecimal='100',fillPriceDecimal='101',priceMultiplierDecimal='2',benchmarkType='decision_price',eventTime=intent['eventTime'],availableAt=intent['availableAt']))
    return out


@pytest.mark.parametrize('failure',[None,'missing','profile','side','duplicate','quantity','hugeordinal','lastpair'])
def test_cost_validation_matches_reference(failure):
    raw=envelope(300);raw['fillCostObservations']=observations(raw)
    obs=raw['fillCostObservations']
    if failure=='missing':obs[-1]['commandId']='notpresent'
    if failure=='profile':obs[-1]['costProfileId']='wrong'
    if failure=='side':obs[-1]['side']='SELL'
    if failure=='duplicate':obs[-1]=copy.deepcopy(obs[0])
    if failure=='quantity':obs[-1]['quantityDecimal']='999'
    if failure=='hugeordinal':obs[-1]['fillOrdinal']=10**80
    if failure=='lastpair':
        raw['orderIntents'][-1]['commandId']=raw['orderIntents'][0]['commandId'];raw['orderIntents'][-1]['clientOrderId']=raw['orderIntents'][0]['clientOrderId'];raw['orderIntents'][-1]['side']='SELL'
    try:expected=baseline.RuntimeParityShadowInputV1.model_validate(raw)
    except Exception as old:
        with pytest.raises(type(old)) as new:current.RuntimeParityShadowInputV1.model_validate(raw)
        assert str(new.value)==str(old)
    else:assert current.RuntimeParityShadowInputV1.model_validate(raw).model_dump()==expected.model_dump()


def test_typed_instance_revalidation_keeps_original_guards():
    parsed=current.RuntimeParityShadowInputV1.model_validate(envelope(300))
    parsed.order_intents.append(parsed.order_intents[0])
    with pytest.raises(ValueError,match='identities must be unique'):current.RuntimeParityShadowInputV1.model_validate(parsed)


def test_cleanup_on_failed_validation(tmp_path,monkeypatch):
    from ati_shared_sdk.common import runtime_parity_validation_index as index
    monkeypatch.setattr(index,'_event_temp_root',lambda:str(tmp_path))
    raw=envelope(300);raw['orderIntents'][-1]['commandId']=raw['orderIntents'][0]['commandId']
    with pytest.raises(ValueError):current.RuntimeParityShadowInputV1.model_validate(raw)
    assert list(tmp_path.iterdir())==[]


def test_observation_quantity_preserves_decimal_context():
    from decimal import localcontext
    raw=envelope(1);raw['orderIntents'][0]['quantityDecimal']='1000'
    item=observations(raw)[0];raw['fillCostObservations']=[]
    for n in range(300):
        raw['fillCostObservations'].append({**item,'fillOrdinal':n,'quantityDecimal':'0.123456789'})
    for precision in [4,7,28]:
        with localcontext() as ctx:
            ctx.prec=precision
            assert current.RuntimeParityShadowInputV1.model_validate(raw).model_dump()==baseline.RuntimeParityShadowInputV1.model_validate(raw).model_dump()


def test_ordinal_beyond_decimal_string_limit():
    raw=envelope(300);raw['fillCostObservations']=observations(raw)
    raw['fillCostObservations'][-1]['fillOrdinal']=10**5000
    assert current.RuntimeParityShadowInputV1.model_validate(raw).fill_cost_observations[-1].fill_ordinal==10**5000
    assert baseline.RuntimeParityShadowInputV1.model_validate(raw).fill_cost_observations[-1].fill_ordinal==10**5000
