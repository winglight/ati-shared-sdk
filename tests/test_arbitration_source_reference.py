"""Independent direct equations from original Pine lines 574-682.

Synthetic closed rows only. No source/calendar/production research assertion.
"""
import importlib
import random
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'src/ati_shared_sdk/common/strategy_semantics'
package = types.ModuleType('review_original_kernels')
package.__path__ = [str(ROOT)]
sys.modules['review_original_kernels'] = package
kernel = importlib.import_module('review_original_kernels.graded_signal_arbitration')


def test_original_pine_grades_shared_cooldown_and_display_masks():
    rng = random.Random(772)
    for mode in ('structure', 'ema', 'off'):
        for threshold in (0, 1, 2):
            params = dict(trendMode=mode, minimumGrade=threshold, cooldownBars=3,
                          requireInducement=True, inducementWindowBars=5,
                          displacementAtr=1.2, showTrend=False, showReversal=True)
            rows, expected, last = [], [], None
            for i in range(300):
                def fired(channel):
                    event = None if rng.random() < .3 else {
                        'direction': rng.choice([-1, 1]), 'source': rng.randrange(4),
                        'sessionOk': rng.choice([False, True]), 'volumeOk': rng.choice([False, True]),
                        'trendOk': rng.choice([False, True]), 'zoneOk': rng.choice([False, True]),
                        'kind': 'SYNTHETIC_TEST_ONLY', 'extreme': 95, 'sweepBar': i,
                    }
                    return {'schemaVersion': 'sweepConfirmation.v1', 'channel': channel, 'fired': event}
                row = dict(symbol='TEST', timeframe='5m', is_closed=True,
                           timestamp=(datetime(2020,1,1,tzinfo=timezone.utc)+timedelta(minutes=5*i)).isoformat(),
                           open=100., high=105., low=95., close=rng.choice([98.,100.,102.]),
                           structureDirection=rng.choice([-1,0,1]), ema200=rng.choice([None,99.,101.]),
                           higherTimeframeDirection=rng.choice([-1,0,1]), atr=rng.choice([None,1.,3.]),
                           inducementBullBar=None if rng.random()<.5 else max(0,i-rng.randrange(8)),
                           inducementBearBar=None if rng.random()<.5 else max(0,i-rng.randrange(8)),
                           volumeAboveThreshold=rng.choice([True,False]),
                           trendConfirmation=fired('trend'), reversalConfirmation=fired('reversal'))
                t, r = row['trendConfirmation']['fired'], row['reversalConfirmation']['fired']
                grade = 0
                if t is not None:
                    d = t['direction']
                    trend = (row['structureDirection']==d if mode=='structure' else
                             row['ema200'] is not None and (row['close']>row['ema200'] if d>0 else row['close']<row['ema200']) if mode=='ema' else True)
                    taken = row['inducementBullBar' if d>0 else 'inducementBearBar']
                    recent = taken is not None and i-taken<=5
                    all_ok = trend and t['sessionOk'] and t['volumeOk'] and recent
                    grade = 0 if not all_ok else 2 if row['higherTimeframeDirection']==d and (t['source']>=1 or recent) else 1
                buy = bool(t and t['direction']>0 and grade>=threshold and (last is None or i-last>=3))
                sell = bool(t and t['direction']<0 and grade>=threshold and (last is None or i-last>=3))
                if buy or sell: last = i
                reversal_grade = 0
                if r is not None:
                    ok = r['sessionOk'] and r['volumeOk'] and r['trendOk'] and r['zoneOk']
                    displacement = (row['atr'] is not None and abs(row['close']-row['open'])>=1.2*row['atr']) or row['volumeAboveThreshold']
                    reversal_grade = 0 if not ok else 2 if r['source']>=1 and displacement else 1
                cool = (last is None or i-last>=3) and not buy and not sell
                rb = bool(r and r['direction']>0 and reversal_grade>=threshold and cool)
                rs = bool(r and r['direction']<0 and reversal_grade>=threshold and cool)
                if rb or rs: last=i
                expected.append((buy,sell,rb,rs,rb,rs,grade,reversal_grade))
                rows.append(row)
            output, _ = kernel.scan_graded_signal_arbitration(rows,params)
            actual = [(r['trendBuy'],r['trendSell'],r['reversalBuy'],r['reversalSell'],
                       r['tradeBuy'],r['tradeSell'],r['signalEvidence']['trendGrade'],
                       r['signalEvidence']['reversalGrade']) for r in output]
            assert actual == expected
