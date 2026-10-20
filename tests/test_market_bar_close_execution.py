"""Synthetic shared-runtime regression, not economic/research evidence."""
from datetime import datetime,timedelta
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.historical_runtime import prepared, replay
from ati_shared_sdk.common.execution_feedback import ExecutionFeedbackLedger, ExecutionFeedbackScope
from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
from test_prepared_historical_replay import fixture,run

@pytest.mark.parametrize('scheduled_exit',[False,True])
@pytest.mark.parametrize('rejection',[None,'pre_trade','pending','final_size'])
@pytest.mark.parametrize('split',[False,True])
@pytest.mark.parametrize('mode,explicit', [('bar_close',False),('next_bar_open',False),('bar_close',True),('bar_close','STOP')])
def test_actual_fill_clock_price_fee_and_chunks(monkeypatch,split,mode,explicit,rejection,scheduled_exit):
    args=fixture('reverse')
    args['execution'].update(defaultQuantity=100,slippageModel={'type':'fixed_ticks','ticks':1,'tickSize':.01})
    for row in args['bars']: row.update(open=102,high=104,low=101,close=103)
    args['bars'][0].update(open=99,high=101,low=98,close=100)
    args['bars'][3].update(open=101,high=104,low=99,close=103)
    first=args['bars'][0]['timestamp']; observations=[]; receipts=[]
    class TrackingLedger(ExecutionFeedbackLedger):
        def record_applied_entry(self,*a,**kw):
            applied=super().record_applied_entry(*a,**kw)
            if applied: receipts.append((a,kw))
            return applied
    def bind(session,w,request,run_id,**kw):
        if session.execution_feedback is None:
            session.execution_feedback=TrackingLedger(ExecutionFeedbackScope(runtime_mode='backtest',run_id=run_id,workflow_hash='synthetic',symbol='QQQ',timeframe='5m',source_identity='synthetic'))
            session.stateful_workflow=SimpleNamespace(execution_feedback_snapshot=None)
    monkeypatch.setattr(replay,'bind_execution_feedback',bind)
    def signals(self,w,bars,request,market,**kw):
        return [dict(action='BUY',intent='OPEN',symbol='QQQ',quantity=100,entryPrice=100,timestamp=b['timestamp'],metadata={'executionFeedbackRef':'synthetic:scheduled-entry'},**({'orderType': explicit if isinstance(explicit,str) else 'LMT'} if explicit else {})) if b['timestamp'].isoformat()==first else dict(action='EXIT_LONG',side='long',symbol='QQQ',timestamp=b['timestamp']) if scheduled_exit and b['timestamp'].isoformat()==args['bars'][5]['timestamp'] else None for b in bars]
    monkeypatch.setattr(prepared._PreparedOwner,'_try_compute_fast_signals',signals)
    async def capture(owner,run_id,w,market,ee,*,final_chunk=True,**kw):
        owner.request.execution.fill_model.type=mode
        if rejection=='pre_trade': owner._entry_risk_allows=lambda *a,**k: False
        if rejection=='pending': owner._evaluate_pending_order_risk=lambda *a,**k: [{'action':'REJECT_ORDER','reason':'synthetic_risk_rejection'}]
        if rejection=='final_size': monkeypatch.setattr('ati_shared_sdk.common.historical_runtime.economics.frozen_entry_limit_reason',lambda *a,**k: 'synthetic_final_sizing_rejection')
        if split:
            one=SimpleNamespace(**vars(market));one.primary_bars=market.primary_bars[:1]
            session=await replay_history_batch(owner,run_id,w,one,ee,**kw,total_bars=len(market.primary_bars),final_chunk=False)
            two=SimpleNamespace(**vars(market));two.primary_bars=market.primary_bars[1:]
            session=await replay_history_batch(owner,run_id,w,two,ee,session,**kw,total_bars=len(market.primary_bars),final_chunk=True)
        else: session=await replay_history_batch(owner,run_id,w,market,ee,final_chunk=final_chunk,**kw)
        observations.append(session);return session
    monkeypatch.setattr(prepared,'replay_history_batch',capture)
    result=run(args)
    if rejection:
        assert not result['trades']
        assert not receipts
        assert sum(observations[0].filled_entry_budget.counts().values())==0
        assert observations[0].pending_order is None
        return
    assert len(result['trades'])==1
    trade=result['trades'][0]
    expected_price=100.01 if mode=='bar_close' and explicit!='STOP' else 102.01
    expected_index=3 if explicit is True else 1 if explicit=='STOP' else 0 if mode=='bar_close' else 1
    expected=datetime.fromisoformat(args['bars'][expected_index]['timestamp'])+ (timedelta(minutes=5) if mode=='bar_close' and not explicit else timedelta())
    assert datetime.fromisoformat(trade['entryTime'])==expected
    assert len(receipts)==1 and receipts[0][0][2]==100
    assert receipts[0][0][3]==expected
    assert trade['entryPrice']==pytest.approx(expected_price)
    if scheduled_exit:
        exit_index=6 if mode=='next_bar_open' else 5
        exit_expected=datetime.fromisoformat(args['bars'][exit_index]['timestamp'])+(timedelta(minutes=5) if mode=='bar_close' else timedelta())
        assert datetime.fromisoformat(trade['exitTime'])==exit_expected
    expected_exit=101.99 if scheduled_exit and mode=='next_bar_open' else 102.99
    assert trade['exitPrice']==pytest.approx(expected_exit)
    assert trade['commission']==pytest.approx(2)
    assert trade['pnl']==pytest.approx((expected_exit-expected_price)*100-2)
    assert sum(observations[0].filled_entry_budget.counts().values())==1
