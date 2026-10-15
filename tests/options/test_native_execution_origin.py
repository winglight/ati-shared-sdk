from copy import deepcopy
import pytest
from pydantic import ValidationError
from algo_trader_broker_sdk.options_events import OptionExecutionOrigin
from ati_shared_sdk.common.options.order_events import BROKER_FACT, NativeExecutionOrigin
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from test_order_events import EXECUTION

ORIGIN = dict(source='custom.execution.feed', order_id='opaque/order/128', native_contract_id='opaque.asset',
              local_symbol='QQQ.OPTION', provider_id='provider-v3', order_namespace='provider.native.orders', match_candidate='opaque:execution')


def test_opaque_native_identity_retains_adapter_declared_source_and_namespace():
    origin = NativeExecutionOrigin(**ORIGIN)
    native = OptionExecutionOrigin(**ORIGIN)
    assert native.order_id == origin.order_id and native.match_candidate == origin.match_candidate
    fact = {**EXECUTION, 'correlation': dict(client_order_ref='atiopt_fixture', broker_order_id=origin.order_id,
               broker_order_session_key=origin.order_namespace), 'native_evidence': ORIGIN}
    assert BROKER_FACT.validate_python(fact).model_dump(mode='json') == fact


@pytest.mark.parametrize('field,value', [('order_id', 'changed'), ('order_namespace', 'changed')])
def test_generic_origin_cannot_change_order_correlation(field,value):
    fact = {**EXECUTION, 'correlation': dict(client_order_ref='atiopt_fixture', broker_order_id=ORIGIN['order_id'],
                broker_order_session_key=ORIGIN['order_namespace']), 'native_evidence': {**ORIGIN,field:value}}
    with pytest.raises((ValidationError,OptionDomainError)):
        BROKER_FACT.validate_python(fact)


def test_legacy_origin_wire_hash_remains_exact():
    identity='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
    old=dict(source='ALPACA_ACTIVITY_FILL',order_id=identity,native_contract_id=identity,local_symbol='QQQ')
    fact={**EXECUTION,'correlation':dict(client_order_ref='atiopt_fixture',broker_order_id=identity,
          broker_order_session_key='ALPACA_ORDER_UUID'),'native_evidence':old}
    assert digest(BROKER_FACT.validate_python(fact).model_dump(mode='json'))==digest(fact)
