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


@pytest.mark.parametrize('kind',['CANDIDATE','FLAT','LONG','TREND','H1_LOW_VOL_TREND','H2_OPEN_HOUR_TREND'])
def test_economic_policies_have_same_capital_no_prefix_orders_and_real_receipts(kind):
    from ati_shared_sdk.common.ml_economic_comparison import summarize_economics
    bars,calendar,adapter=market()
    evaluation={'mode':'DETERMINISTIC_ECONOMIC','kind':kind,'episodeIds':{'2025-01-07','2025-01-08'},'trainVolatilityMedian':.5}
    if kind=='CANDIDATE':
        evaluation['candidate']={'implementation':'LINEAR_DISCRETE_IQL_V1',
            'normalization':{'mean':[0.]*44,'scale':[1.]*44},
            'policy':{'weights':[[0.]*44 for _ in range(3)],'bias':[0.,0.,1.]}}
    rows,proof=asyncio.run(collect_episodes(bars,columns={
        'trend_slope_24':[.001]*len(bars),'atr_percentile_60':[.4]*len(bars)},
        feature_names=['trend_slope_24','atr_percentile_60'],calendar=calendar,adapter=adapter,evaluation=evaluation))
    assert all(r['behaviorAction']==0 for r in rows if r['episodeId']=='2025-01-06')
    selected=[r for r in rows if r['episodeId'] in evaluation['episodeIds']]
    assert selected[0]['executionOutcome']['equityBeforeUsd']==100000
    assert all(r['executionOutcome']['positionAfter']==0 for r in selected if r['terminal'])
    result=summarize_economics(selected,initial_cash=100000)
    assert result['netPnlUsd']==pytest.approx(proof['tradeMetrics']['totalPnl'])
    if kind=='FLAT':assert result['commissionUsd']==result['netPnlUsd']==0
    else:assert result['commissionUsd']>0
    if kind=='H2_OPEN_HOUR_TREND':
        assert all(r['behaviorAction']==0 for r in selected if r['decisionTime'][11:16]>'15:30')


def test_repaired_h2_has_exactly_twelve_eligible_decisions_after_warmup():
    bars,calendar,adapter=market()
    rows,_=asyncio.run(collect_episodes(bars,columns={'trend_slope_24':[.001]*len(bars)},
        feature_names=['trend_slope_24'],calendar=calendar,adapter=adapter,
        evaluation={'mode':'DETERMINISTIC_ECONOMIC','kind':'H2_POST_WARMUP_TREND',
                    'episodeIds':{d['date'] for d in calendar}}))
    for day in calendar:
        active=[r for r in rows if r['episodeId']==day['date'] and r['behaviorAction']!=0]
        assert len(active)==12
        assert [r['step'] for r in active]==list(range(3,15))
