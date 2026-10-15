from copy import copy,deepcopy
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.broker.instrument_query import BrokerContract,contract_result
from ati_shared_sdk.common.broker.client import _contract_payload


@pytest.mark.parametrize('payload',[
    dict(symbol='SPY',secType='STK',exchange='SMART',currency='USD',conId=1),
    dict(symbol='SPY',secType='STK',exchange='AUTO',currency='USD',assetId='opaque-asset'),
    dict(symbol='MNQ',secType='FUT',exchange='CME',currency='USD',lastTradeDateOrContractMonth='20261218',localSymbol='MNQZ6'),
    dict(symbol='SPY',secType='OPT',exchange='SMART',currency='USD',lastTradeDateOrContractMonth='20261016',strike=600,right='C',multiplier='100'),
    dict(symbol='EUR',secType='CASH',currency='USD',exchange='IDEALPRO'),
    dict(symbol='QQQ',secType='STK',nativeBinding=dict(provider='provider-v3',id='opaque/id'),unknownProviderData=['retain','exact'])])
def test_descriptor_preserves_all_native_economic_identity_fields_without_sdk_objects(payload):
    query=BrokerContract(payload)
    assert _contract_payload(query)==payload
    assert query.symbol==payload['symbol']
    assert copy(query)==deepcopy(query)==query
    returned=contract_result(payload,like=query)
    assert type(returned) is BrokerContract and dict(returned)==payload
    assert dict(contract_result(payload,like=SimpleNamespace(symbol=payload['symbol'])))==payload
    assert type(contract_result(payload,like={})) is dict


def test_descriptor_mutation_does_not_mutate_original_or_another_query():
    original=BrokerContract(symbol='SPY',secType='STK')
    changed=copy(original)
    changed.exchange='EXPLICIT'
    assert original.exchange=='' and changed.exchange=='EXPLICIT'
    assert original.conId==0 and 'conId' not in original
    with pytest.raises(AttributeError):original.nonexistent_field


def test_legacy_attribute_results_are_normalized_without_losing_opaque_provider_fields():
    from ati_shared_sdk.common.broker.instrument_query import contract_descriptor
    original=SimpleNamespace(symbol='SPY',secType='STK',providerBinding={'id':'opaque'},_internal='private')
    value=contract_descriptor(original)
    assert value==dict(symbol='SPY',secType='STK',providerBinding={'id':'opaque'})
    assert contract_descriptor({}) is None and contract_descriptor(object()) is None
