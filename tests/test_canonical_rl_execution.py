"""Real shared replay receipts on a small synthetic market, not market evidence."""
import asyncio
import copy
from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.ml_canonical_rl import collect_episodes, digest, execution_reward
from ati_shared_sdk.common.ml_signal_workflow import target_position_workflow


def market():
    bars=[];calendar=[]
    for day in ['2025-01-06','2025-01-07','2025-01-08']:
        op=datetime.fromisoformat(day+'T09:30:00').replace(tzinfo=ZoneInfo('America/New_York')).astimezone(UTC)
        cl=op+timedelta(hours=6,minutes=30)
        calendar.append({'date':day,'sessionOpen':op.isoformat(),'sessionClose':cl.isoformat()})
        for i in range(78):
            price=20000+(i%15)*.5
            stamp=op+timedelta(minutes=5*i)
            bars.append({'symbol':'MNQ','timestamp':stamp,'availableAt':stamp+timedelta(minutes=5),
                'open':price,'high':price+1,'low':price-1,'close':price+.25,'volume':1000})
    workflow=target_position_workflow(model_strategy_id='test',symbol='MNQ',timeframe='5m')
    workflow['executionProfile']['timezone']='America/New_York'
    adapter={'workflow':workflow,'execution':{'initialCash':100000.,'defaultQuantity':1.,
        'currency':'USD','commissionModel':'IBKR_DEFAULT','feeProfileId':'fee_profile.ibkr_default.v1',
        'fillModel':'next_bar_open','slippageModel':{'type':'fixed_ticks','ticks':0.,'tickSize':.25},
        'marketSession':'RTH','flattenAtEnd':True},'calendarHash':digest(calendar),
        'sourceVersionId':'synthetic-explicit','datasetId':'synthetic-MNQ', 'observationLookbackBars':4}
    return bars,calendar,adapter


def test_real_replay_fees_terminal_clock_and_reward_units():
    bars,calendar,adapter=market()
    rows,proof=asyncio.run(collect_episodes(bars,columns={'trend_slope_24':[.001]*len(bars)},
        feature_names=['trend_slope_24'],calendar=calendar,adapter=adapter))
    assert proof['causalEvidence']['status']=='PASS'
    assert proof['closedTrades']>0
    assert len({r['episodeId'] for r in rows})==3
    assert all(r['decisionTime']<r['outcomeAvailableAt'] for r in rows)
    assert all(r['behaviorAction']==0 for r in rows if r['step']<3)
    commissions=sum(r['executionOutcome']['commissionUsd'] for r in rows)
    assert commissions==pytest.approx(1.24*proof['closedTrades'])
    assert sum(r['executionOutcome']['netEquityDeltaUsd'] for r in rows)==pytest.approx(proof['tradeMetrics']['totalPnl'])
    contract=proof['executionContract'];outcome=rows[-1]['executionOutcome']
    reward,_=execution_reward(outcome,{'pnlWeight':1,'turnoverPenalty':0,'drawdownPenalty':0,'riskPenalty':0},contract)
    assert reward==pytest.approx(outcome['netEquityDeltaUsd']/100000.)
    bad=copy.deepcopy(outcome);bad['equityAfterUsd']+=1
    with pytest.raises(ValueError,match='receipt_invalid'):
        execution_reward(bad,{'pnlWeight':1,'turnoverPenalty':0,'drawdownPenalty':0,'riskPenalty':0},contract)


def test_changed_calendar_is_rejected_before_replay():
    bars,calendar,adapter=market();calendar[0]['sessionClose']=calendar[1]['sessionClose']
    with pytest.raises(ValueError,match='calendar_hash_mismatch'):
        asyncio.run(collect_episodes(bars,columns={'trend_slope_24':[.001]*len(bars)},
            feature_names=['trend_slope_24'],calendar=calendar,adapter=adapter))
