import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.ee_engine import EEContext, EEPosition, EEMarketSnapshot, evaluate_ee, initialize_ee_entry_protection
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def compiled(mode, value):
    return compile_strategy_v3_exit({'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [
        {'ruleId': 'initial', 'layer': 'risk', 'semantic': 'hard_stop.fixed_points', 'triggerParams': {'mode': 'fixed_points', 'unit': 'points', 'value': 2}},
        {'ruleId': 'target', 'layer': 'profit', 'semantic': f'take_profit.{mode}', 'triggerParams': {'mode': mode, 'value': value}},
    ]}, timeframe='5m')


@pytest.mark.parametrize('side,sign', [('long', 1), ('short', -1)])
@pytest.mark.parametrize('mode,value,distance', [('atr_multiple', 3, 6), ('fixed_points', 4, 4)])
def test_entry_target_survives_atr_change_and_context_restore(side, sign, mode, value, distance):
    spec = compiled(mode, value)
    context = EEContext(position=EEPosition(symbol='TEST', side=side, entryPrice=100, quantity=10))
    seeded = initialize_ee_entry_protection(spec, context, atr=2, timeframe='5m')
    assert seeded['takeProfit'] == 100 + sign * distance
    restored = EEContext.model_validate(context.model_dump(by_alias=True))
    before = evaluate_ee(spec, restored, EEMarketSnapshot(price=100 + sign * (distance - .1), atr=.1, timeframe='5m', isBarClose=True))
    assert before.action.type != 'EXIT_POSITION'
    crossed = evaluate_ee(spec, restored, EEMarketSnapshot(price=100 + sign * distance, atr=20, timeframe='5m', isBarClose=True))
    assert crossed.action.type == 'EXIT_POSITION'
    assert crossed.action.target_price == 100 + sign * distance
    assert restored.risk.initial_atr == 2


def test_active_context_cannot_reconstruct_entry_atr_from_later_quote():
    spec = compiled('atr_multiple', 3)
    context = EEContext(position=EEPosition(symbol='TEST', side='long', entryPrice=100, quantity=10), state='ACTIVE')
    context.risk.initial_risk_points = 2
    context.risk.initial_stop_price = 98
    context.risk.current_stop_price = 98
    decision = evaluate_ee(spec, context, EEMarketSnapshot(price=101, atr=4, timeframe='5m', isBarClose=True))
    assert decision.action.type == 'NOTIFY'
    assert decision.action.reason == 'take_profit_missing_entry_atr'
    assert context.risk.initial_atr is None
    stop = evaluate_ee(spec, context, EEMarketSnapshot(price=97, atr=4, timeframe='5m', isBarClose=True))
    assert stop.action.type == 'EXIT_POSITION', 'missing ATR must not disable protective exits'


@pytest.mark.parametrize('mode', ['atr_multiple', 'fixed_points'])
@pytest.mark.parametrize('value', [0, -1, True, False, None])
def test_invalid_distance_is_rejected(mode, value):
    with pytest.raises(ValueError, match='finite positive'):
        compiled(mode, value)


@pytest.mark.parametrize('mode', ['atr_multiple', 'fixed_points'])
@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_nonfinite_distance_is_rejected_at_schema_boundary(mode, value):
    # Canonical decimal validation rejects these before semantic distance checks.
    with pytest.raises(ValidationError) as error:
        compiled(mode, value)
    errors = error.value.errors()
    assert len(errors) == 1
    assert errors[0]['loc'] == ('rules', 1, 'triggerParams')
    assert errors[0]['type'] == 'value_error'
    assert errors[0]['msg'] == 'Value error, decimal values must be finite'



def test_entry_initialization_rejects_missing_atr_instead_of_inventing_distance():
    with pytest.raises(ValueError, match='persisted entry ATR'):
        initialize_ee_entry_protection(compiled('atr_multiple', 3), EEContext(position=EEPosition(
            symbol='TEST', side='long', entryPrice=100, quantity=10)), timeframe='5m')
