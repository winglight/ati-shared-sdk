"""Opaque Runner instrument queries; native SDK objects stay in adapters."""
from collections.abc import Mapping


class BrokerContract(dict):
    """Preserve every qualified provider field and the existing wire spelling.

    Attribute access lets existing financial consumers migrate without turning
    this descriptor into a provider's SDK object. Empty legacy fields are reads,
    not invented qualified identities.
    """
    _defaults = dict(conId=0, symbol='', secType='', exchange='', primaryExchange='', currency='',
        localSymbol='', tradingClass='', lastTradeDateOrContractMonth='', strike=0.0, right='',
        multiplier='', includeExpired=False, secIdType='', secId='')

    def __getattr__(self, name):
        if name in self:
            return self[name]
        if name in self._defaults:
            return self._defaults[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        self[name] = value

    @classmethod
    def create(cls, **fields):
        return cls(fields)


def contract_result(payload, *, like):
    if not isinstance(payload, Mapping):
        return payload
    if isinstance(like, Mapping) and not isinstance(like, BrokerContract):
        return payload
    return BrokerContract(payload)


def contract_descriptor(value):
    """Normalize a transport result without importing or constructing native SDKs."""
    if isinstance(value,BrokerContract):
        return value
    if isinstance(value,Mapping):
        return BrokerContract(value) if any(key in value for key in ('symbol','secType','conId','nativeBinding')) else None
    if not hasattr(value,'symbol') or not hasattr(value,'secType'):
        return None
    fields={key:child for key,child in getattr(value,'__dict__',{}).items() if not key.startswith('_')}
    if not fields:
        fields={key:getattr(value,key) for key in BrokerContract._defaults if hasattr(value,key)}
    return BrokerContract(fields)
