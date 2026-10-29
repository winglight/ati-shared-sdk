from copy import deepcopy
from datetime import UTC, datetime, timedelta
import pytest
from ati_shared_sdk.common.market_data.daily_execution_clock import (
    build_daily_minute_proof, validate_daily_proof, resolve_daily_execution_clock, digest,
)


def stamp(value): return datetime.fromisoformat(value.replace('Z','+00:00'))
def text(value): return value.isoformat().replace('+00:00','Z')
def rows(opened, closed):
    value=stamp(opened); result=[]
    while value<stamp(closed):
        result.append((value,100.,100.,100.,100.,0.));value+=timedelta(minutes=1)
    return result

def fixture(first='2025-10-10',second='2025-10-13',
            first_open='2025-10-09T22:00:00Z',first_close='2025-10-10T21:00:00Z',
            second_open='2025-10-12T22:00:00Z',second_close='2025-10-13T21:00:00Z'):
    lower,upper=stamp(first+'T00:00:00Z'),stamp(second+'T00:00:00Z')+timedelta(days=1)
    days=[];day=lower
    while day<upper:
        key=day.date().isoformat(); intervals=[]
        if key==first: intervals=[dict(openTime=first_open,closeTime=first_close)]
        if key==second: intervals=[dict(openTime=second_open,closeTime=second_close)]
        days.append(dict(tradeDate=key,matchingIntervals=intervals));day+=timedelta(days=1)
    calendar=dict(schemaVersion='daily-matching-calendar.v1',instrumentId='future.MNQ',calendarId='synthetic-explicit-test-calendar',
        evidenceRef='fixture:not-production-calendar',startDate=first,endDateExclusive=upper.date().isoformat(),days=days)
    proofs=[build_daily_minute_proof(instrument_id='future.MNQ', rows=rows(o,c),trade_date_label=d+'T00:00:00Z',source_contract='MNQZ5@2025-12-19T00:00:00Z')
            for d,o,c in [(first,first_open,first_close),(second,second_open,second_close)]]
    return proofs,calendar


def binding(proof):return dict(expected_proof_hash=proof['proofHash'],expected_source_minute_hash=proof['sourceMinuteHash'],expected_source_contract=proof['sourceContract'])
def run(proofs,calendar,**kwargs):
    return resolve_daily_execution_clock(*proofs,previous_binding=binding(proofs[0]),current_binding=binding(proofs[1]),
        previous_ohlcv=[100.,100.,100.,100.,0.],current_ohlcv=[100.,100.,100.,100.,0.],
        calendar=calendar,expected_calendar_hash=digest(calendar),**kwargs)


def test_friday_weekend_label_and_actual_open_are_distinct():
    proofs,calendar=fixture();before=deepcopy((proofs,calendar));clock=run(proofs,calendar)
    assert clock['tradeDateLabel']=='2025-10-13T00:00:00Z'
    assert clock['expectedOpenTime']==clock['observedOpenTime']=='2025-10-12T22:00:00Z'
    assert clock['signalAvailableAt']=='2025-10-10T22:00:00Z'
    assert (proofs,calendar)==before and 'close' not in clock and 'open' not in clock


@pytest.mark.parametrize('args,expected',[
    (('2025-03-07','2025-03-10','2025-03-06T23:00:00Z','2025-03-07T22:00:00Z','2025-03-09T22:00:00Z','2025-03-10T21:00:00Z'),'2025-03-09T22:00:00Z'),
    (('2025-10-31','2025-11-03','2025-10-30T22:00:00Z','2025-10-31T21:00:00Z','2025-11-02T23:00:00Z','2025-11-03T22:00:00Z'),'2025-11-02T23:00:00Z'),
])
def test_dst_uses_declared_calendar_not_fixed_utc_offset(args,expected):
    proofs,calendar=fixture(*args)
    assert run(proofs,calendar)['expectedOpenTime']==expected


def test_explicit_half_day_keeps_conservative_availability_not_early_close():
    proofs,calendar=fixture(first_close='2025-10-10T17:00:00Z')
    assert proofs[0]['lastMinuteTime']=='2025-10-10T16:59:00Z'
    assert run(proofs,calendar)['signalAvailableAt']=='2025-10-10T22:00:00Z'


@pytest.mark.parametrize('drop',[0,50,-1])
def test_missing_minute_with_identical_daily_ohlcv_still_fails(drop):
    proofs,calendar=fixture();source=rows('2025-10-12T22:00:00Z','2025-10-13T21:00:00Z');source.pop(drop)
    broken=build_daily_minute_proof(instrument_id='future.MNQ', rows=source,trade_date_label=proofs[1]['tradeDateLabel'],source_contract=proofs[1]['sourceContract'])
    assert broken['dailyOhlcvHash']==proofs[1]['dailyOhlcvHash']
    proofs[1]=broken
    with pytest.raises(ValueError,match='expected_minutes_unavailable'):run(proofs,calendar)


def test_missing_calendar_day_or_uncovered_scope_cannot_be_a_holiday_inference():
    proofs,calendar=fixture();calendar['days'].pop(1)
    with pytest.raises(ValueError,match='calendar_scope_incomplete'):run(proofs,calendar)
    proofs,calendar=fixture();calendar['days'][-1]['matchingIntervals']=[]
    with pytest.raises(ValueError,match='scope_or_session_missing'):run(proofs,calendar)


def test_source_hash_and_proof_tampering_rejected():
    proofs,_=fixture();proof=proofs[0]
    with pytest.raises(ValueError,match='source_binding_mismatch'):
        validate_daily_proof(proof,expected_proof_hash=proof['proofHash'],expected_source_minute_hash='b'*64,expected_source_contract='MNQZ5',daily_ohlcv=[100]*4+[0])
    tampered=deepcopy(proof);tampered['firstMinuteTime']='2025-10-09T22:01:00Z'
    with pytest.raises(ValueError,match='source_binding_mismatch'):
        validate_daily_proof(tampered,**binding(proof),daily_ohlcv=[100]*4+[0])


def test_delayed_signal_availability_cannot_fill_at_already_past_open():
    proofs,calendar=fixture()
    proofs[0]=build_daily_minute_proof(instrument_id='future.MNQ', rows=rows('2025-10-09T22:00:00Z','2025-10-10T21:00:00Z'),
        trade_date_label=proofs[0]['tradeDateLabel'],source_contract=proofs[0]['sourceContract'],available_at='2025-10-12T22:01:00Z')
    with pytest.raises(ValueError,match='signal_unavailable_at_expected_open'):run(proofs,calendar)


def test_missing_daily_bar_not_skipped_to_next_observed():
    proofs,calendar=fixture();calendar['days'][2]['matchingIntervals']=[dict(openTime='2025-10-12T00:00:00Z',closeTime='2025-10-12T00:01:00Z')]
    with pytest.raises(ValueError,match='next_session_missing'):run(proofs,calendar)


@pytest.mark.parametrize('legacy',[{},dict(timestamp='2025-10-10T00:00:00Z'),dict(schemaVersion='bar_clock.v1')])
def test_legacy_never_silently_upgraded(legacy):
    with pytest.raises(ValueError,match='complete_source_proof_required'):
        validate_daily_proof(legacy,expected_proof_hash='a'*64,expected_source_minute_hash='b'*64,expected_source_contract='MNQZ5',daily_ohlcv=[100]*4+[0])


def test_calendar_hash_mismatch_rejected():
    proofs,calendar=fixture()
    with pytest.raises(ValueError,match='calendar_binding_mismatch'):
        resolve_daily_execution_clock(*proofs,previous_binding=binding(proofs[0]),current_binding=binding(proofs[1]),
            previous_ohlcv=[100]*4+[0],current_ohlcv=[100]*4+[0],calendar=calendar,expected_calendar_hash='a'*64)


def test_calendar_hash_work_is_limited_to_two_relevant_days(monkeypatch):
    import ati_shared_sdk.common.market_data.daily_execution_clock as module
    proofs,calendar=fixture()
    calendar['startDate']='2025-10-09'
    calendar['days'].insert(0,dict(tradeDate='2025-10-09',matchingIntervals=[dict(openTime='2025-10-08T22:00:00Z',closeTime='2025-10-09T21:00:00Z')]))
    actual=module._sequence_hash;counts=[]
    def counted(values):
        values=list(values);counts.append(len(values));return actual(values)
    monkeypatch.setattr(module,'_sequence_hash',counted)
    assert run(proofs,calendar)['expectedOpenTime']=='2025-10-12T22:00:00Z'
    assert counts==[1380,1380]


def test_calendar_product_and_owner_contract_binding_cannot_be_mixed():
    proofs,calendar=fixture();calendar['instrumentId']='future.MES'
    with pytest.raises(ValueError,match='instrument_calendar_mismatch'):run(proofs,calendar)
    with pytest.raises(ValueError,match='source_binding_mismatch'):
        validate_daily_proof(proofs[0],expected_proof_hash=proofs[0]['proofHash'],
            expected_source_minute_hash=proofs[0]['sourceMinuteHash'],expected_source_contract='MNQH6',daily_ohlcv=[100]*4+[0])


@pytest.mark.parametrize('volume',[0.1,2**53+1])
def test_unsupported_volume_domain_rejected_without_rounding_source(volume):
    with pytest.raises(ValueError,match='integer_volume_required'):
        build_daily_minute_proof([(stamp('2025-10-12T22:00:00Z'),100,100,100,100,volume)],
            trade_date_label='2025-10-13T00:00:00Z',source_contract='MNQZ5',instrument_id='future.MNQ')


def test_total_volume_precision_limit_rejected():
    with pytest.raises(ValueError,match='volume_precision_exceeded'):
        build_daily_minute_proof([(stamp('2025-10-12T22:00:00Z')+timedelta(minutes=i),100,100,100,100,2**53) for i in range(2)],
            trade_date_label='2025-10-13T00:00:00Z',source_contract='MNQZ5',instrument_id='future.MNQ')


def test_offline_integrity_result_contains_no_current_day_price_or_future_features():
    proofs,calendar=fixture();clock=run(proofs,calendar)
    assert set(clock)=={'schemaVersion','signalAvailableAt','tradeDateLabel','expectedOpenTime',
        'observedOpenTime','calendarHash','sourceProofHash','previousSourceProofHash'}
