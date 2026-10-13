"""Nonfinancial IB API identity notices; never acknowledgement or execution."""
import re
import json
from ..options.errors import require
from ..options.order_events import BrokerFactBatch


def native_json(value):
    # Native bytes retain IB sentinel integers/floats. Only the projected LINK
    # belongs to the interoperable domain; unrelated fields are not authority.
    def pairs(items):
        result = {}
        for key, child in items:
            require(key not in result, 'NATIVE_EVENT_INVALID', 'Duplicate native JSON field.')
            result[key] = child
        return result
    return json.loads(value, object_pairs_hook=pairs)


def ib_pending_identity(raw, observed):
    if observed.broker != 'IBKR' or raw['source'] not in {'IB_OPTION_CALLBACK','IB_OPTION_SUBMISSION'}:
        return None
    value = native_json(raw['raw_payload'])
    if raw['source']=='IB_OPTION_CALLBACK':
        if (value.get('kind') not in {'openOrder','orderStatus'}
                or value.get('state',{}).get('status') not in {'ApiPending','PendingSubmit'}):
            return None
        native=value['order']
    else:
        if value.get('observations')!=[]:
            return None
        value=native_json(value['preparation'])
        require(value.get('source')=='IB_OPTION_PREPARATION_V1','NATIVE_EVENT_INVALID','Unknown native preparation notice.')
        native=value['order']
    account=native.get('account')
    prefix='DU' if observed.environment=='PAPER' else 'U'
    require(isinstance(account,str) and account==value.get('native_account_ref') and account.startswith(prefix)
            and (observed.environment=='PAPER' or not account.startswith('DU')),
            'NATIVE_EVENT_INVALID','Pending IB identity differs from its actual account or environment.')
    client,order,reference=native.get('clientId'),native.get('orderId'),native.get('orderRef')
    require(type(client) is int and client>=0 and type(order) is int and order>0
            and isinstance(reference,str) and re.fullmatch(r'atiopt_[0-9a-f]{40}',reference) is not None,
            'NATIVE_EVENT_INVALID','Pending IB identity needs its retained API client and order reference.')
    permanent = native.get('permId', 0)
    require(type(permanent) is int and permanent >= 0, 'NATIVE_EVENT_INVALID', 'Invalid native permanent identity.')
    return BrokerFactBatch(kind='BATCH',facts=[dict(kind='LINK',leg_id=None,correlation=dict(
        client_order_ref=reference,broker_order_id=str(permanent) if permanent else f'api:{client}:{order}',
        broker_order_session_key='IBKR_PERM_ID' if permanent else f'IBKR_API_GENERATION_{observed.expected_generation}'))])
