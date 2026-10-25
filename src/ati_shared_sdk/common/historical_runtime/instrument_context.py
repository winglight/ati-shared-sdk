"""Frozen instrument metadata scoped to one isolated historical execution.

Context variables keep concurrent worker threads and nested replays isolated.
Consumers without frozen evidence retain the existing instrument defaults.
"""
from contextvars import ContextVar
from functools import wraps
import math

_INSTRUMENT = ContextVar('historical_frozen_instrument', default=None)


def frozen_instrument_value(symbol, key):
    value = _INSTRUMENT.get()
    return value.get(key) if value and str(value.get('symbol', '')).upper() == str(symbol).upper() else None


def with_frozen_instrument(function):
    @wraps(function)
    def execute(*args, **kwargs):
        instrument = kwargs.get('instrument')
        valid = isinstance(instrument, dict) and instrument.get('assetClass') in {'equity', 'etf'} and instrument.get('currency') == 'USD' and instrument.get('pointValue') == 1
        tick = instrument.get('tickSize') if valid else None
        valid = valid and isinstance(tick, (int, float)) and not isinstance(tick, bool) and math.isfinite(tick) and tick > 0
        if not valid:
            return function(*args, **kwargs)
        token = _INSTRUMENT.set(dict(instrument))
        try:
            return function(*args, **kwargs)
        finally:
            _INSTRUMENT.reset(token)
    return execute
