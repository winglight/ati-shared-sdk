from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Event

import pytest

from ati_shared_sdk.common.screener_strategy import (
    PATTERN_SEMANTICS, ScreenerPatternState, ScreenerStrategyContract,
)
from ati_shared_sdk.common.historical_runtime.screener import run_portfolio

OPEN = datetime(2026, 10, 20, 13, 30, tzinfo=timezone.utc)


def contract(pattern='ORB15'):
    return ScreenerStrategyContract.model_validate({
        'schemaVersion': 'ati-screener-strategy.v1', 'workflowId': 'test-local-screener',
        'name': pattern, 'description': 'Test fixture, no real market evidence.', 'usage': 'SCREENER',
        'pattern': pattern, 'timeframe': '5m', 'timezone': 'America/New_York', 'semantics': PATTERN_SEMANTICS,
        'parameters': {'entryStart': '10:00' if pattern == 'CONSOLIDATION_BREAKOUT' else '09:45',
            'entryEnd': '10:15' if pattern == 'ORB15' else '10:45', 'stopAtrBuffer': '.1', 'targetR': '2',
            'riseAtr': '1.5', 'consolidationAtr': '.8', 'breakoutVolumeMultiple': '1.5', 'flattenMinutesBeforeClose': 5},
        'risk': {'perTradeLoss': '50', 'maxNotional': '10000', 'maxPositions': 1, 'dailyEntries': 2,
            'cooldownSeconds': 7200, 'lossCountStop': 2, 'accountDailyLoss': '200', 'maxStopAtr': '1.5', 'maxChaseAtr': '.2'},
    })


def bar(at, o=100, h=100.5, lo=99.5, c=100, v=100):
    return {'timestamp': at.isoformat(), 'start': at.isoformat(), 'end': (at+timedelta(minutes=5)).isoformat(),
            'open': o, 'high': h, 'low': lo, 'close': c, 'volume': v, 'is_closed': True}


def state(pattern='ORB15', selected=OPEN):
    result = ScreenerPatternState(contract(pattern), selected, OPEN, OPEN+timedelta(hours=6, minutes=30))
    for i in range(20):
        result.on_closed_bar(bar(OPEN-timedelta(days=1)+timedelta(minutes=i*5)))
    return result


def test_orb_uses_fixed_opening_range_and_first_complete_post_selection_bar():
    runtime = state(selected=OPEN+timedelta(minutes=20))
    for i in range(3):
        assert runtime.on_closed_bar(bar(OPEN+timedelta(minutes=5*i))) is None
    # A later high cannot redraw the 15-minute opening range.
    assert runtime.on_closed_bar(bar(OPEN+timedelta(minutes=15), 100.3, 105, 100.2, 100.4)) is None
    proposal = runtime.on_closed_bar(bar(OPEN+timedelta(minutes=20), 100.4, 101.2, 100.3, 101))
    assert proposal['failureLevel'] == 100.5
    assert proposal['executeAt'] == (OPEN+timedelta(minutes=25)).isoformat()
    assert proposal['stopPrice'] == pytest.approx(100.2 - .1*proposal['atr'])
    restored = ScreenerPatternState.restore(runtime.snapshot())
    assert restored.on_closed_bar(bar(OPEN+timedelta(minutes=25), 101, 102, 100.9, 101.5)) is None


def test_vwap_first_touch_is_consumed_after_two_bars_and_survives_restore():
    runtime = state('VWAP_FIRST_PULLBACK')
    values = [(100,100.5,99.5,100.4,100), (100.4,100.9,100.3,100.8,100),
              (100.8,105,100.7,103,10), (101.8,102,100.4,101,100),
              (101,102.2,100.8,101.5,100), (101.5,102.3,100.7,101.6,100)]
    for i, values_at in enumerate(values):
        assert runtime.on_closed_bar(bar(OPEN+timedelta(minutes=i*5), *values_at)) is None
        if i == 4:
            runtime = ScreenerPatternState.restore(runtime.snapshot())
    assert runtime.first_touch_used and runtime.pullback is None
    assert runtime.on_closed_bar(bar(OPEN+timedelta(minutes=30), 101.6,104,100.6,103)) is None


def test_consolidation_does_not_redraw_frozen_breakout_after_a_wick():
    runtime = state('CONSOLIDATION_BREAKOUT', OPEN+timedelta(minutes=20))
    values = [(100,101.1,99.9,101), (101,102.3,100.9,102.2), (102.2,104.2,102.1,104),
              (104,104.1,103.8,104), (104,104.2,103.8,104), (104,104.1,103.8,104)]
    for i, row in enumerate(values):
        assert runtime.on_closed_bar(bar(OPEN+timedelta(minutes=i*5), *row)) is None
    assert runtime.formation['breakout'] == 104.2
    assert runtime.on_closed_bar(bar(OPEN+timedelta(minutes=30),104,106,103.9,104.1,100)) is None
    proposal = runtime.on_closed_bar(bar(OPEN+timedelta(minutes=35),104.1,104.7,104,104.5,200))
    assert proposal['failureLevel'] == 104.2
    assert proposal['stopPrice'] == pytest.approx(103.8 - .1*proposal['atr'])


def prepared(symbol, key, *, close=OPEN+timedelta(hours=6, minutes=30), chase=False):
    rows = []
    for i in range(int((close-OPEN).total_seconds()/300)):
        at = OPEN+timedelta(minutes=i*5)
        row = bar(at)
        if i == 3: row = bar(at,100.2,100.6,100.2,100.4)
        if i == 4: row = bar(at,100.4,101.2,100.3,101)
        if i >= 5: row = bar(at,101,101.5,100.9,101)
        if i == 5: row = bar(at,105 if chase else 101,105.2 if chase else 104,100.9,103)
        rows.append(row)
    selected = OPEN+timedelta(minutes=20)
    warmup = [bar(OPEN-timedelta(days=1)+timedelta(minutes=i*5)) for i in range(20)]
    return {'instrument': {'instrumentId': key,'symbol': symbol,'assetClass':'equity','currency':'USD','pointValue':1,'tickSize':.01},
        'selected_at':selected.isoformat(), 'warmup_bars':warmup+[row for row in rows if row['end']<=selected.isoformat()],
        'bars':[row for row in rows if row['start']>=selected.isoformat()]}


def run(instances):
    from ati_shared_sdk.common.execution_templates import RUN_TEMPLATE_DEFAULT
    execution = RUN_TEMPLATE_DEFAULT.defaults_by_run_type['backtest']['execution']
    return run_portfolio(contract=contract().model_dump(mode='json',by_alias=True), execution=execution,
        instances=instances, session={'sessionDate':'2026-10-20','sessionOpen':OPEN.isoformat(),
        'sessionClose':(OPEN+timedelta(hours=6,minutes=30)).isoformat()}, cancelled=Event())


def test_shared_portfolio_prevents_same_bar_cross_symbol_capacity_lookahead():
    result = run([prepared('TESTA','test-a'),prepared('TESTB','test-b')])
    assert result['tradeCount'] == 1
    assert result['trades'][0]['symbol'] == 'TESTA'
    assert result['blockedReasons']['PORTFOLIO_POSITION_CAPACITY'] == 1
    assert result['ledger']['entries'] == 1
    opening = next(item for item in result['decisions'] if item['kind']=='OPEN')
    assert Decimal(opening['expectedStopLoss']) <= 50
    assert Decimal(result['fees']) > 0
    assert Decimal(result['endingCash']) == Decimal(result['initialCash'])+Decimal(result['netRealizedPnl'])


def test_next_open_chase_limit_skips_instead_of_filling_at_confirmation_close():
    result = run([prepared('TESTA','test-a',chase=True)])
    assert result['tradeCount'] == 0
    assert result['blockedReasons']['ENTRY_PRICE_CHASE_LIMIT'] == 1
    assert result['endingCash'] == result['initialCash']


def test_missing_flatten_bar_is_not_a_zero_pnl_day():
    instance = prepared('TESTA','test-a')
    instance['bars'] = instance['bars'][:-1]
    with pytest.raises(ValueError,match='FLATTEN_BAR_MISSING'):
        run([instance])


@pytest.mark.parametrize('change', [{'high': float('nan')}, {'volume': -1}, {'low': 110}, {'open': True}])
def test_invalid_closed_bar_cannot_poison_recoverable_pattern_state(change):
    runtime = state('ORB15', OPEN+timedelta(minutes=20))
    before = runtime.snapshot()
    invalid = {**bar(OPEN+timedelta(minutes=20)), **change}
    with pytest.raises(ValueError, match='SCREENER_BAR_VALUES_INVALID'):
        runtime.on_closed_bar(invalid)
    assert runtime.snapshot() == before
