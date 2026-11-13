from datetime import UTC, datetime, timedelta
import json
import math
import pytest
from ati_shared_sdk.common.source_execution_contract import (
    SOURCE_HASH,SOURCE_CODE_HASH,SourceExecutionContract,SourceExecutionHistoryBinding,
    PineAtrState,project_atr_bracket,canonical_source_execution_contract,source_code_hash,
)


def contract(**kw):
    return SourceExecutionContract(sourceHash=SOURCE_HASH,sourceCodeHash=SOURCE_CODE_HASH,
        instrumentId='future.MNQ',**kw)


def test_fixed_source_variant_and_canonical_hash_are_stable():
    c=contract();assert canonical_source_execution_contract(c)==canonical_source_execution_contract(c.model_dump())
    assert SourceExecutionContract.model_validate_json(c.model_dump_json()).contract_hash==c.contract_hash
    assert c.calcOnEveryTick is True and c.evaluationPolicy=='historical_bar_close_no_fill_recalculation.v1'
    assert c.sessionTimezone=='America/Chicago' and c.sessionTimezoneBasis=='instrument_exchange'
    assert source_code_hash('a\n')!=source_code_hash('a')


@pytest.mark.parametrize('field,value',[
    ('useTrail',True),('useVWAP',True),('calcOnOrderFills',True),('useBarMagnifier',True),
    ('processOrdersOnClose',False),('quantity',2),('quantity',True),('useSession',1),
    ('sessionTimezone','America/New_York'),('atrLength',13),('stopAtrMultiple',1.3),
    ('initialCapital',100000),('commissionPerContract',0),('executionMode','live_tick'),
])
def test_variant_is_not_silently_coerced(field,value):
    with pytest.raises(ValueError):contract(**{field:value})


def test_identity_required_and_model_copy_cannot_bypass_boundary():
    with pytest.raises(ValueError):SourceExecutionContract(instrumentId='future.MNQ')
    raw=contract().model_dump();raw['sourceHash']='0'*64
    with pytest.raises(ValueError):canonical_source_execution_contract(raw)
    forged=contract().model_copy(update={'useTrail':True})
    with pytest.raises(ValueError):canonical_source_execution_contract(forged)


def test_history_is_separate_required_frozen_evidence():
    c=contract()
    with pytest.raises(ValueError):SourceExecutionHistoryBinding(contractHash=c.contract_hash)
    b=SourceExecutionHistoryBinding(historyOrigin='2020-01-01T00:00:00Z',historySourceVersionId='bars-v1',sourceManifestHash='a'*64,contractHash=c.contract_hash)
    assert b.historyOrigin.tzinfo==UTC
    assert b.binding_hash!=c.contract_hash
    assert SourceExecutionHistoryBinding.model_validate_json(b.model_dump_json()).binding_hash==b.binding_hash
    assert b.model_copy(update={'historySourceVersionId':'bars-v2'}).binding_hash!=b.binding_hash
    with pytest.raises(ValueError):SourceExecutionHistoryBinding(historyOrigin='2020-01-01',historySourceVersionId='bars-v1',sourceManifestHash='a'*64,contractHash=c.contract_hash)


def test_rma_seed_and_recurrence_not_partial_window_sma():
    state=PineAtrState(identity='fixture',length=14);t=datetime(2020,1,1,tzinfo=UTC)
    for i in range(13):assert state.update(t+timedelta(minutes=i),101.,99.,100.) is None
    assert state.update(t+timedelta(minutes=13),101.,99.,100.)==2
    assert state.update(t+timedelta(minutes=14),107.,93.,100.)==pytest.approx(40/14)
    value=state.update(t+timedelta(minutes=15),101.,99.,100.)
    assert value==pytest.approx(((40/14)*13+2)/14)
    assert value!=pytest.approx((13*2+14)/14)


def test_gap_true_range_uses_previous_close_no_timestamp_reset():
    state=PineAtrState(identity='fixture',length=2)
    assert state.update('2020-01-01T12:00Z',101.,99.,100.) is None
    assert state.update('2020-01-05T12:00Z',121.,119.,120.)==11.5


@pytest.mark.parametrize('split',[0,1,13,14,15,23])
def test_restore_matches_unsplit_across_seed_and_active_state(split):
    rows=[(datetime(2020,1,1,tzinfo=UTC)+timedelta(minutes=i),100+i%5,90.,95.) for i in range(30)]
    def feed(state,items):return [state.update(*r) for r in items]
    expected=feed(PineAtrState(identity='seed-v1'),rows)
    state=PineAtrState(identity='seed-v1');before=feed(state,rows[:split])
    state=PineAtrState.restore(json.loads(json.dumps(state.snapshot())),identity='seed-v1')
    assert before+feed(state,rows[split:])==expected


def test_invalid_bar_does_not_mutate_state_and_duplicate_rejected():
    state=PineAtrState(identity='id');state.update('2020-01-01T00:00Z',101.,99.,100.)
    snapshot=state.snapshot()
    for args in [('2020-01-01T00:00Z',101.,99.,100.),('2020-01-02T00:00Z',math.nan,99.,100.),
                 ('2020-01-02T00:00',101.,99.,100.),('2020-01-02T00:00Z',99.,101.,100.)]:
        with pytest.raises(ValueError):state.update(*args)
        assert state.snapshot()==snapshot
    with pytest.raises(ValueError):PineAtrState.restore(snapshot,identity='other')


@pytest.mark.parametrize('side',['long','short'])
def test_bracket_moves_both_ways_not_ratchet_or_entry_atr(side):
    c=contract();sign=1 if side=='long' else -1
    values=[]
    for atr in [10.,20.,5.]:
        b=project_atr_bracket(c,side=side,average_price=100.,atr=atr,position_id='lot1',evaluated_at='2020-01-01T00:00Z')
        assert b.stop_price==100-sign*atr*1.2 and b.target_price==100+sign*atr*1.6
        assert b.source_order_id==('L-Exit' if side=='long' else 'S-Exit')
        assert b.from_entry==('Long' if side=='long' else 'Short')
        assert b.position_id=='lot1' and b.contract_hash==c.contract_hash
        assert type(b).model_validate_json(b.model_dump_json())==b
        values.append(b.stop_price)
    assert len(set(values))==3


def test_no_position_or_unseeded_atr_does_not_invent_bracket():
    c=contract();kw=dict(average_price=100.,position_id='lot',evaluated_at='2020-01-01T00:00Z')
    assert project_atr_bracket(c,side=None,atr=10.,**kw) is None
    assert project_atr_bracket(c,side='long',atr=None,**kw) is None
    assert project_atr_bracket(c,side='long',atr=0.,**kw).stop_price==100.
    for atr in [math.nan,-1.,True]:
        with pytest.raises(ValueError):project_atr_bracket(c,side='long',atr=atr,**kw)


def test_registered_marker_is_exact_and_cannot_bind_another_contract():
    from ati_shared_sdk.common.source_execution_contract import build_source_execution_ee_rule,validate_source_execution_ee_params
    r=build_source_execution_ee_rule(contract());p=r['triggerParams']
    assert r['semantic']=='source_execution.pine_atr_bracket.v1'
    assert r['layer']=='state' and validate_source_execution_ee_params(p)==p
    for patch in [{'contractHash':'0'*64},{'instrumentId':'future.NQ'},{'extra':True},{'sourceCodeHash':'0'*64}]:
        with pytest.raises(ValueError):validate_source_execution_ee_params({**p,**patch})


def test_arithmetic_overflow_rejected_before_state_mutation():
    state=PineAtrState(identity='id');snap=state.snapshot()
    with pytest.raises(ValueError):state.update('2020-01-01T00:00Z',1e308,-1e308,0.)
    assert state.snapshot()==snap


def test_checkpoint_cannot_change_atr_length_under_same_binding():
    state=PineAtrState(identity='id');snap=state.snapshot();snap['length']=2
    with pytest.raises(ValueError,match='length mismatch'):PineAtrState.restore(snap,identity='id')


def signal_state():
    from ati_shared_sdk.common.source_execution_contract import PineSourceSignalState
    return PineSourceSignalState(contract(),identity='seed-v1')


def test_source_indicators_seed_and_strict_reclaim_equations():
    s=signal_state();t=datetime(2020,1,2,16,tzinfo=UTC)
    rows=[s.update(t+timedelta(minutes=i),100.+i) for i in range(15)]
    assert rows[0].ema_fast==rows[0].ema_trend==100
    assert rows[1].ema_fast==pytest.approx((2/22)*101+(1-2/22)*100)
    assert all(r.rsi is None for r in rows[:14]) and rows[14].rsi==100
    assert not any(r.long_signal or r.short_signal for r in rows)
    s.update(t+timedelta(minutes=15),100.)
    result=s.update(t+timedelta(minutes=16),200.)
    assert result.long_signal and not result.short_signal and result.rsi>=52


def test_source_short_is_symmetric_and_position_filter_not_fabricated():
    s=signal_state();t=datetime(2020,1,2,16,tzinfo=UTC)
    rows=[s.update(t+timedelta(minutes=i),114.-i) for i in range(15)]
    assert rows[-1].rsi==0
    s.update(t+timedelta(minutes=15),114.)
    result=s.update(t+timedelta(minutes=16),10.)
    assert result.short_signal and not result.long_signal and result.rsi<=48


def test_previous_equality_is_not_reclaim_even_when_crossing_and_rsi_pass():
    s=signal_state();t=datetime(2020,1,2,16,tzinfo=UTC)
    for i in range(15):s.update(t+timedelta(minutes=i),100.)
    result=s.update(t+timedelta(minutes=15),200.)
    assert result.rsi==100 and result.ema_trend<200 and not result.long_signal


@pytest.mark.parametrize('instant,allowed',[
    ('2020-01-02T15:29:00Z',False),('2020-01-02T15:30:00Z',True),
    ('2020-01-02T21:59:00Z',True),('2020-01-02T22:00:00Z',False),
    ('2020-07-02T14:29:00Z',False),('2020-07-02T14:30:00Z',True),
    ('2020-07-02T21:00:00Z',False),
])
def test_session_uses_exchange_dst_and_bar_open(instant,allowed):
    assert signal_state().update(instant,100.).allow_trade is allowed


@pytest.mark.parametrize('split',[0,1,13,14,15,30])
def test_signal_checkpoint_preserves_ema_rsi_reclaim_and_seed(split):
    from ati_shared_sdk.common.source_execution_contract import PineSourceSignalState
    rows=[(datetime(2020,1,2,16,tzinfo=UTC)+timedelta(minutes=i),100.+((i*7)%23)) for i in range(40)]
    full=signal_state();expected=[full.update(*r) for r in rows]
    s=signal_state();observed=[s.update(*r) for r in rows[:split]]
    s=PineSourceSignalState.restore(json.loads(json.dumps(s.snapshot())),contract=contract(),identity='seed-v1')
    observed += [s.update(*r) for r in rows[split:]]
    assert observed==expected and s.snapshot()==full.snapshot()
    with pytest.raises(ValueError):PineSourceSignalState.restore(s.snapshot(),contract=contract(),identity='other')


def test_history_binding_requires_actual_manifest_hash():
    base=dict(historyOrigin='2020-01-01T00:00:00Z',historySourceVersionId='bars-v1',contractHash=contract().contract_hash)
    with pytest.raises(ValueError):SourceExecutionHistoryBinding(**base)
    with pytest.raises(ValueError):SourceExecutionHistoryBinding(**base,sourceManifestHash='g'*64)
    a=SourceExecutionHistoryBinding(**base,sourceManifestHash='a'*64)
    b=SourceExecutionHistoryBinding(**base,sourceManifestHash='b'*64)
    assert a.binding_hash != b.binding_hash
