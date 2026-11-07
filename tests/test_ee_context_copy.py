"""Candidate-copy differential tests use public synthetic economic inputs only."""
import asyncio
from copy import deepcopy
from datetime import datetime, UTC

import pytest
from ati_shared_sdk.common import ee_engine
from ati_shared_sdk.common.ee_engine import EEContext, EEPosition, EEMarketSnapshot, evaluate_ee
from ati_shared_sdk.common.exit_protection import ProtectionBar, MainProtectionState
from ati_shared_sdk.common.historical_runtime import replay
from ati_shared_sdk.common.historical_runtime.ee_context_copy import clone_ee_context
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec


def spec():
    def rule(name, type_, layer, params):
        return dict(ruleId=name, type=type_, layer=layer, params=params)
    return ExitEngineSpec.model_validate({'strategyEESpec': {'runtime': {'timeframe': '5m'}, 'layers': {
        'risk': [rule('stop', 'hardStop', 'risk', {'mode': 'fixed_points', 'value': 2})],
        'profit': [
            rule('be', 'breakEven', 'profit', {'activateAtRR': 1.2, 'offset': 0}),
            rule('partial', 'partialTakeProfit', 'profit', {'levels': [{'atRR': 2, 'closePercent': .5}]}),
            rule('main', 'mainProtection', 'profit', {'stages': [
                {'stageId': 'atr', 'activation': {'threshold': 1.8}, 'reference': {'mode': 'atr', 'distance': 2.2}},
                {'stageId': 'mfe', 'activation': {'metric': 'mfe_r', 'threshold': 3},
                 'reference': {'mode': 'bar_retrace', 'fraction': .5, 'impulse': {'minRangeAtr': 1.5, 'minCloseLocation': .75}}},
            ]}),
        ],
        'state': [rule('reverse', 'reverseSignal', 'state', {'mode': 'reduce_then_close', 'policy': 'close_only'})],
    }}})


def history_bar(i):
    return ProtectionBar(key=str(i), open=100, high=101, low=99, close=100, atr=1)


def context(n=0, side='long'):
    c = EEContext(position=EEPosition(symbol='MNQ', side=side, quantity=2, entryPrice=100))
    c.protection_states['main'] = MainProtectionState(bars=[history_bar(i) for i in range(n)])
    return c


def normalized(decision):
    value = decision.model_dump()
    value.pop('decision_id'); value.pop('timestamp')
    return value


@pytest.mark.parametrize('history', [0, 14, 101])
@pytest.mark.parametrize('count', [0, 1, 3])
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('restore', [False, True])
def test_batch_equivalent_and_isolated(monkeypatch, history, count, side, restore):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return datetime(2020, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(ee_engine, 'datetime', Clock)
    a = context(history, side); b = deepcopy(a); engine = spec()
    signs = 1 if side == 'long' else -1
    observed = set()
    for i, delta in enumerate([0, 1, 2.5, 4.1, 5, 7, 7.1, 3, -4]):
        price = 100 + signs * delta
        market = EEMarketSnapshot(price=price, open=price-signs*2, high=max(price,price-signs*2)+.1,
            low=min(price,price-signs*2)-.1, atr=1, timeframe='5m', isBarClose=True, barIndex=200+i)
        signals = [dict(symbol='MNQ', action='BUY' if side=='long' else 'SELL', side=side),
                   dict(symbol='OTHER', action='SELL', side='short'),
                   dict(symbol='MNQ', action='SELL' if side=='long' else 'BUY', side='short' if side=='long' else 'long')][:count]
        old_a, old_b = a.model_dump(), b.model_dump()
        with monkeypatch.context() as patch:
            patch.setattr(replay, 'clone_ee_context', lambda c: c.model_copy(deep=True))
            da, next_a, sa = replay.evaluate_exit_batch(engine, a, market, signals)
        db, next_b, sb = replay.evaluate_exit_batch(engine, b, market, signals)
        assert a.model_dump() == old_a and b.model_dump() == old_b
        assert normalized(da) == normalized(db)
        assert next_a.model_dump() == next_b.model_dump() and sa == sb
        observed.add(da.action.type)
        # Mutating a returned history bar must not mutate the caller's history.
        if b.protection_states['main'].bars:
            next_b.protection_states['main'].bars[0].close = 123
            assert b.model_dump() == old_b
            next_b.protection_states['main'].bars[0].close = next_a.protection_states['main'].bars[0].close
        a,b = next_a,next_b
        if restore:
            a = EEContext.model_validate_json(a.model_dump_json())
            b = EEContext.model_validate_json(b.model_dump_json())
    if count < 3:
        assert {'PLACE_STOP', 'MOVE_STOP', 'PARTIAL_EXIT', 'EXIT_POSITION'} <= observed
        assert {'be', 'partial'} <= a.triggered_rules.keys()
        assert a.protection_states['main'].stage_id == 'mfe'


def test_aliases_containers_and_candidates_are_independent():
    original = context(14)
    original.orders['nested'] = {'items': [1]}
    original.triggered_rules['nested'] = {'values': [2]}
    original.protection_states['main'].bars.append(original.protection_states['main'].bars[0])
    a,b = clone_ee_context(original),clone_ee_context(original)
    assert a.model_dump() == original.model_dump()
    assert a.protection_states['main'].bars[0] is a.protection_states['main'].bars[-1]
    a.protection_states['main'].bars[0].close = 444
    a.orders['nested']['items'].append(3)
    a.triggered_rules['nested']['values'].append(4)
    a.protection_states['main'].bars.clear()
    assert b.model_dump() == original.model_dump()


@pytest.mark.parametrize('field', ['position', 'risk', 'state_metrics'])
def test_scalar_core_models_preserve_aliases_and_fall_back_for_future_mutable_fields(field):
    original = context()
    model = getattr(original, field)
    original.orders['modelAlias'] = model
    original.orders['dictionaryAlias'] = model.__dict__
    copied = clone_ee_context(original)
    assert copied.orders['modelAlias'] is getattr(copied, field)
    assert copied.orders['dictionaryAlias'] is getattr(copied, field).__dict__
    assert getattr(copied, field).__dict__ is not model.__dict__
    model.__dict__['future'] = {'items': [1]}
    copied = clone_ee_context(original)
    getattr(copied, field).__dict__['future']['items'].append(2)
    assert model.__dict__['future'] == {'items': [1]}


def test_future_mutable_fields_and_subclasses_use_deepcopy():
    class ExtendedBar(ProtectionBar):
        annotations: list[int] = []
    original = context()
    extra = ExtendedBar(key='e', open=100, high=101, low=99, close=100, annotations=[1])
    # Also cover unchecked future/model_construct mutable content in base type.
    unchecked = history_bar(1); unchecked.__dict__['future'] = {'items':[2]}
    original.protection_states['main'].bars = [extra,unchecked]
    clone = clone_ee_context(original)
    clone.protection_states['main'].bars[0].annotations.append(3)
    clone.protection_states['main'].bars[1].__dict__['future']['items'].append(4)
    assert extra.annotations == [1] and unchecked.__dict__['future'] == {'items':[2]}


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
def test_late_candidate_exception_does_not_mutate_caller(monkeypatch, error):
    original=context(101); before=original.model_dump(); evaluate=replay.evaluate_ee; calls=0
    def fail(spec_, ctx, market):
        nonlocal calls
        calls+=1
        result=evaluate(spec_,ctx,market)
        if calls==2: raise error('synthetic candidate failure')
        return result
    monkeypatch.setattr(replay,'evaluate_ee',fail)
    with pytest.raises(error,match='synthetic'):
        replay.evaluate_exit_batch(spec(),original,EEMarketSnapshot(price=100,atr=1),[{'action':'BUY','side':'long'}])
    assert original.model_dump()==before


def test_model_container_aliases_are_preserved_without_sharing_originals():
    original = context(2)
    bars = original.protection_states['main'].bars
    bars[1].__dict__ = bars[0].__dict__
    original.orders['bar_data'] = bars[0].__dict__
    cloned = clone_ee_context(original)
    copied = cloned.protection_states['main'].bars
    assert copied[0].__dict__ is copied[1].__dict__ is cloned.orders['bar_data']
    assert copied[0].__dict__ is not bars[0].__dict__
    copied[0].close = 555
    assert copied[1].close == 555 and bars[0].close == 100


@pytest.mark.parametrize('kind', ['unknown_state', 'unknown_bars', 'unknown_states', 'dict_subclass', 'set_subclass', 'nonstring_fields'])
def test_unchecked_future_shapes_fall_back_without_new_errors(kind):
    class FutureDict(dict): pass
    class FutureSet(set): pass
    original = context(1)
    state = original.protection_states['main']
    bar = state.bars[0]
    if kind == 'unknown_state': original.protection_states['future'] = {'mutable': [1]}
    elif kind == 'unknown_bars': state.__dict__['bars'] = None
    elif kind == 'unknown_states': original.__dict__['protection_states'] = None
    elif kind == 'dict_subclass': object.__setattr__(bar, '__dict__', FutureDict(bar.__dict__))
    elif kind == 'set_subclass': object.__setattr__(bar, '__pydantic_fields_set__', FutureSet(bar.__pydantic_fields_set__))
    elif kind == 'nonstring_fields': bar.__pydantic_fields_set__.add(17)
    clone = clone_ee_context(original)
    expected = original.model_copy(deep=True)
    assert clone == expected
    if kind == 'unknown_state':
        clone.protection_states['future']['mutable'].append(2)
        assert original.protection_states['future']['mutable'] == [1]


def test_fields_set_metadata_matches_pydantic_nonmemoized_copy():
    original = context(2)
    bars = original.protection_states['main'].bars
    object.__setattr__(bars[1], '__pydantic_fields_set__', bars[0].__pydantic_fields_set__)
    original.orders['fields'] = bars[0].__pydantic_fields_set__
    for cloned in (original.model_copy(deep=True), clone_ee_context(original)):
        copied = cloned.protection_states['main'].bars
        assert copied[0].__pydantic_fields_set__ is not copied[1].__pydantic_fields_set__
        assert copied[0].__pydantic_fields_set__ is not cloned.orders['fields']
        copied[0].__pydantic_fields_set__.add('future')
        assert 'future' not in original.orders['fields']


@pytest.mark.parametrize('name', ['__pydantic_private__', '__pydantic_extra__'])
def test_top_private_extra_aliases_retain_original_separate_copy_domains(name):
    original = context(14)
    original.orders['shared'] = {'items': [1]}
    object.__setattr__(original, name, {'same': original.orders['shared']})
    for cloned in (original.model_copy(deep=True), clone_ee_context(original)):
        assert getattr(cloned, name)['same'] == cloned.orders['shared']
        assert getattr(cloned, name)['same'] is not cloned.orders['shared']
        getattr(cloned, name)['same']['items'].append(2)
        assert cloned.orders['shared'] == original.orders['shared'] == {'items': [1]}
