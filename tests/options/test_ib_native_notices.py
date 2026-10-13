import json
from ati_shared_sdk.common.broker.ib_native_notices import ib_pending_identity
from ati_shared_sdk.common.options.models import ExecutionTarget


def test_native_sentinels_are_not_domain_numbers_and_pending_is_not_a_fill():
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper', profile_id='ibkr_paper', expected_generation=11)
    value = dict(kind='orderStatus', native_account_ref='DU12345', state={'status': 'ApiPending'},
        order=dict(account='DU12345', clientId=1, orderId=2390, permId=0,
            orderRef='atiopt_'+'a'*40, scalePriceAdjustInterval=9223372036854775807))
    raw = dict(source='IB_OPTION_CALLBACK', raw_payload=json.dumps(value).encode())
    fact = ib_pending_identity(raw, target)
    assert [item.kind for item in fact.facts] == ['LINK']
    assert fact.facts[0].correlation.broker_order_id == 'api:1:2390'
    value['kind'] = 'execDetails'
    raw['raw_payload'] = json.dumps(value).encode()
    assert ib_pending_identity(raw, target) is None


def test_pending_submit_keeps_permanent_identity_without_acknowledging():
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper', profile_id='ibkr_paper', expected_generation=11)
    value = dict(kind='openOrder', native_account_ref='DU12345', state={'status':'PendingSubmit'},
        order=dict(account='DU12345',clientId=1,orderId=24692,permId=1987241350,orderRef='atiopt_'+'a'*40))
    fact = ib_pending_identity(dict(source='IB_OPTION_CALLBACK',raw_payload=json.dumps(value).encode()),target)
    assert [item.kind for item in fact.facts] == ['LINK']
    assert fact.facts[0].correlation.broker_order_session_key == 'IBKR_PERM_ID'
