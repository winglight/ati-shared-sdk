"""Long-calendar field projection preserves native economic guard outcomes."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from ati_shared_sdk.common.historical_runtime import economics as current
from ati_shared_sdk.common.historical_runtime.models import StudioBacktestExecutionConfig
from historical_economics_reference import research_execution_policy as reference


def outcome(call):
    try:
        return ('return', call())
    except Exception as error:
        return (type(error), str(error))


@pytest.mark.parametrize('limits', [None, {}, {'allowShort': False},
    {'allowShort': True, 'maxGrossLeverage': 1, 'maxPositionFraction': .2},
    {'maxGrossLeverage': 0}, {'maxPositionFraction': float('nan')}])
@pytest.mark.parametrize('side', ['BUY', 'SELL', 'SHORT'])
@pytest.mark.parametrize('equity', [None, 10000, 0])
def test_native_long_calendar_matches_full_serialization(limits, side, equity):
    execution = StudioBacktestExecutionConfig(hardLimits=deepcopy(limits),
        noOvernightSessionWindows=[{'symbol': 'MNQ', 'session': index,
            'metadata': {'source': 'synthetic-calendar-fixture'}} for index in range(1600)])
    args = dict(side=side, quantity=1, price=100, point_value=20, equity=equity,
        gross_notional=1000, symbol_notional=500)
    assert outcome(lambda: current.frozen_entry_limit_reason(execution, **args)) == outcome(
        lambda: reference.frozen_entry_limit_reason(execution, **args))
    for signal in ({'side': side}, {'side': side, 'intent': 'REDUCE_ONLY'},
                   {'action': 'CLOSE_SHORT'}, {'action': side}):
        assert current.frozen_short_entry_blocked(execution, signal) == reference.frozen_short_entry_blocked(execution, signal)


def test_projection_honors_nested_model_serialization_and_mutable_limits():
    class Limits(BaseModel):
        allowShort: bool
    execution = StudioBacktestExecutionConfig(hardLimits=Limits(allowShort=False))
    assert current._frozen_hard_limits(execution) == execution.model_dump(mode='python', by_alias=True)['hardLimits']
    assert current.frozen_short_entry_blocked(execution, {'side': 'SELL'})
    execution.hardLimits.allowShort = True
    assert not current.frozen_short_entry_blocked(execution, {'side': 'SELL'})
    execution.hardLimits = {'allowShort': False}
    assert current.frozen_short_entry_blocked(execution, {'side': 'SELL'})


@pytest.mark.parametrize('kind', ['adapter', 'subclass', 'instance'])
def test_custom_dump_protocol_remains_full_and_uncached(kind):
    seen = []
    def dump(*, mode, by_alias):
        seen.append((mode, by_alias))
        return {'hardLimits': {'allowShort': len(seen) != 1}}
    if kind == 'adapter':
        execution = SimpleNamespace(model_dump=dump)
    elif kind == 'subclass':
        class Custom(StudioBacktestExecutionConfig):
            def model_dump(self, *, mode, by_alias):
                return dump(mode=mode, by_alias=by_alias)
        execution = Custom()
    else:
        execution = StudioBacktestExecutionConfig()
        object.__setattr__(execution, 'model_dump', dump)
    assert current.frozen_short_entry_blocked(execution, {'side': 'SELL'})
    assert not current.frozen_short_entry_blocked(execution, {'side': 'SELL'})
    assert seen == [('python', True), ('python', True)]


def test_native_projection_does_not_dump_the_calendar(monkeypatch):
    execution = StudioBacktestExecutionConfig(hardLimits={'allowShort': False},
        noOvernightSessionWindows=[{'symbol': 'MNQ', 'session': i} for i in range(1600)])
    serializer = execution.__pydantic_serializer__
    observed = []
    class ObservedSerializer:
        def to_python(self, value, **kwargs):
            observed.append(kwargs.get('include'))
            return serializer.to_python(value, **kwargs)
    object.__setattr__(execution, '__pydantic_serializer__', ObservedSerializer())
    assert current.frozen_short_entry_blocked(execution, {'side': 'SELL'})
    assert observed == [{'hardLimits'}]
