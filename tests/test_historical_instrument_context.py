from concurrent.futures import ThreadPoolExecutor
from ati_shared_sdk.common.historical_runtime.instrument_context import with_frozen_instrument
from ati_shared_sdk.common.historical_runtime.prices import execution_price_increment
from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin
import pytest

@with_frozen_instrument
def replay(*,instrument,fail=False):
    if fail:raise RuntimeError('cancelled')
    return execution_price_increment(instrument['symbol']),HistoricalEconomicsMixin._point_value(instrument['symbol'])

def inst(tick,symbol='ABC'):
    return dict(symbol=symbol,assetClass='equity',currency='USD',pointValue=1,tickSize=tick)

def test_parallel_instrument_ticks_are_scoped_and_the_default_does_not_change():
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda tick:replay(instrument=inst(tick)),[.0001,.01]*20))
    assert results==[(.0001,1),(.01,1)]*20
    assert execution_price_increment('ABC')==.01

def test_context_is_restored_after_failure_and_explicit_equity_identity_beats_future_symbol_defaults():
    with pytest.raises(RuntimeError):replay(instrument=inst(.0001),fail=True)
    assert execution_price_increment('ABC')==.01
    assert replay(instrument=inst(.0001,'ES'))==(.0001,1)
    assert HistoricalEconomicsMixin._point_value('ES')==50
