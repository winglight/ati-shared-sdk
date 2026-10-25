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


@pytest.mark.parametrize("asset_class", ["equity", "etf"])
def test_frozen_point_value_matches_identity_not_futures_symbol(asset_class):
    @with_frozen_instrument
    def values(*, instrument):
        return tuple(HistoricalEconomicsMixin._point_value(symbol)
                     for symbol in ("ES", "es", "MES", "UNKNOWN"))

    instrument = dict(inst(.01, "eS"), assetClass=asset_class)
    assert values(instrument=instrument) == (1.0, 1.0, 5.0, 1.0)
    assert HistoricalEconomicsMixin._point_value("ES") == 50.0


@pytest.mark.parametrize("fail", [False, True])
def test_nested_point_value_scope_restores_outer_and_default(fail):
    @with_frozen_instrument
    def inner(*, instrument):
        assert HistoricalEconomicsMixin._point_value("ES") == 50.0
        assert HistoricalEconomicsMixin._point_value("MES") == 1.0
        if fail:
            raise RuntimeError("cancelled")

    @with_frozen_instrument
    def outer(*, instrument):
        assert HistoricalEconomicsMixin._point_value("ES") == 1.0
        if fail:
            with pytest.raises(RuntimeError, match="cancelled"):
                inner(instrument=inst(.01, "MES"))
        else:
            inner(instrument=inst(.01, "MES"))
        assert HistoricalEconomicsMixin._point_value("ES") == 1.0
        assert HistoricalEconomicsMixin._point_value("MES") == 5.0

    outer(instrument=inst(.01, "ES"))
    assert HistoricalEconomicsMixin._point_value("ES") == 50.0
    assert HistoricalEconomicsMixin._point_value("MES") == 5.0


def test_parallel_point_values_are_isolated_from_other_frozen_identities():
    from threading import Barrier
    barrier = Barrier(2)

    @with_frozen_instrument
    def values(*, instrument):
        barrier.wait(timeout=5)
        return (HistoricalEconomicsMixin._point_value("ES"),
                HistoricalEconomicsMixin._point_value("MES"))

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda symbol: values(instrument=inst(.01, symbol)),
                                ["ES", "MES"]))
    assert results == [(1.0, 5.0), (50.0, 1.0)]
    assert HistoricalEconomicsMixin._point_value("ES") == 50.0
    assert HistoricalEconomicsMixin._point_value("MES") == 5.0
