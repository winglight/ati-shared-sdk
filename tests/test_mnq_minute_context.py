from datetime import datetime, UTC, timedelta
from pathlib import Path
import pytest
from ati_shared_sdk.common.market_data.context_calendar import expected_mnq_context_slots, recognized_mnq_context_source
from ati_shared_sdk.common.market_data.context_coverage import ContextCoverageAccumulator, context_available_prefix_count
from ati_shared_sdk.common.market_data.read_semantics import MNQ_MINUTE_CONTEXT_SOURCE_SEMANTICS as SEMANTICS, DATABENTO_INTRADAY_CLOCK_VERSION

START=datetime(2023,7,6,tzinfo=UTC)
END=START+timedelta(hours=2)

def accumulator(start=START,end=END):
    return ContextCoverageAccumulator(symbol='MNQ',timeframe='15m',instrument_id='future.MNQ',calendar_code='CME_FUTURES',
        start=start,end=end,source_version='immutable-source-v1',source_manifest='a'*64)

def actual_rows(start=START,end=END):
    return [{**row,'sourceContextSemantics':SEMANTICS,'closed':True}
            for row in expected_mnq_context_slots('15m',start,end)['slots']]

def evidence(rows=None):
    acc=accumulator();acc.add_timing_rows(actual_rows() if rows is None else rows);return acc.finalize()

def test_complete_prefix_uses_completion_not_label():
    proof=evidence()
    assert proof['expectedBars']==8
    assert context_available_prefix_count(proof,as_of=START+timedelta(minutes=14))==0
    assert context_available_prefix_count(proof,as_of=START+timedelta(minutes=15))==1
    assert context_available_prefix_count(proof,as_of=END)==8
    assert proof['contextProof']['calendarVersion']=='cme-mnq-15m-eth-context.2019-2023.v1'

def test_delayed_first_bar_holds_prefix_and_missing_bar_is_not_invented():
    rows=actual_rows();rows[0]['availableAt']=START+timedelta(minutes=45)
    proof=evidence(rows)
    assert context_available_prefix_count(proof,as_of=START+timedelta(minutes=30))==0
    assert context_available_prefix_count(proof,as_of=START+timedelta(minutes=45))==3
    proof=evidence(actual_rows()[1:])
    assert proof['observedBars']==7
    assert context_available_prefix_count(proof,as_of=END)==7

@pytest.mark.parametrize('change',[
    {'sourceContextSemantics':'databento_glbx_ohlcv_1h.utc_hour.v1'},
    {'closed':False},{'closed':None},{'closed':'true'},
    {'aggregationBoundary':None},{'aggregationBoundary':START+timedelta(hours=1)},
    {'availableAt':None},{'availableAt':START}, {'end':START+timedelta(hours=1)},
])
def test_no_relabelling_or_incomplete_evidence(change):
    row=actual_rows()[0];row.update(change)
    with pytest.raises(ValueError):accumulator().add_timing_rows([row])

@pytest.mark.parametrize('kind',['duplicate','offgrid','counts','missing','calendar','semantics'])
def test_proof_tampering_or_invalid_rows_fail(kind):
    rows=actual_rows()
    if kind=='duplicate':rows.append(dict(rows[0]))
    if kind=='offgrid':
        row=dict(rows[0]);row['timestamp']+=timedelta(minutes=1);rows.append(row)
    proof=evidence(rows)
    if kind=='counts':proof['observedBars']-=1
    if kind=='missing':proof['contextProof']['missingBarTimestamps']=[START.isoformat()]
    if kind=='calendar':proof['contextProof']['calendarEvidenceHash']='0'*64
    if kind=='semantics':proof['contextProof']['sourceSemantics']='hourly'
    with pytest.raises(ValueError):context_available_prefix_count(proof,as_of=END)

@pytest.mark.parametrize('start,end',[(datetime(2019,5,5,tzinfo=UTC),START),
    (datetime(2023,12,31,tzinfo=UTC),datetime(2024,1,2,tzinfo=UTC)),
    (START.replace(tzinfo=None),END),(END,START)])
def test_evidence_bounds_fail_closed(start,end):
    with pytest.raises(ValueError):expected_mnq_context_slots('15m',start,end)

def test_all_supported_intervals_no_pause_bridge_or_partial_slot():
    from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_matching_sessions
    start=datetime(2019,5,6,tzinfo=UTC);end=datetime(2024,1,1,tzinfo=UTC)
    calendar=cme_equity_matching_sessions('future.MNQ',start,end)
    expected=[]
    for session in calendar['sessions']:
        for interval in session['matchingIntervals']:
            opened,closed=interval['startTime'],interval['endTime']
            # Independent integer UTC epoch grid; never round source timestamps.
            lower=int(opened.timestamp());stamp=((lower+899)//900)*900
            while stamp+900<=closed.timestamp():
                label=datetime.fromtimestamp(stamp,UTC)
                if start<=label<end:expected.append(label)
                stamp+=900
    actual=expected_mnq_context_slots('15m',start,end)['slots']
    assert [row['timestamp'] for row in actual]==sorted(expected)
    assert all(row['aggregationBoundary']==row['availableAt']==row['timestamp']+timedelta(minutes=15) for row in actual)
    # Historical daily 15:15--15:30 Chicago pause is not a missing bar.
    assert datetime(2020,6,1,20,15,tzinfo=UTC) not in expected
    assert datetime(2020,6,1,20,30,tzinfo=UTC) in expected

def test_query_bounds_select_labels_without_rebasing_grid():
    slots=expected_mnq_context_slots('15m',START+timedelta(minutes=7),START+timedelta(minutes=23))['slots']
    assert [r['timestamp'] for r in slots]==[START+timedelta(minutes=15)]
    assert slots[0]['availableAt']==START+timedelta(minutes=30)

def test_legacy_source_recognizer_does_not_invent_new_metadata():
    # Minute-source authentication belongs to the physical-file reader's
    # existing UTC-floor importer contract, not this older hourly helper.
    attrs=dict(provider='databento',dataset='GLBX.MDP3',sourceSchema='ohlcv-1m',priceAdjustment='none',
        rolloverPolicy='expiration_utc_date')
    assert not recognized_mnq_context_source('future.MNQ','15m',attrs)


@pytest.mark.parametrize('timeframe',['1h','1d'])
def test_old_calendar_and_coverage_hash_unchanged(timeframe):
    import json
    golden=json.loads((Path(__file__).parent/'context_legacy_0cb5cd22.json').read_text())[timeframe]
    start=datetime(2023,7,3,tzinfo=UTC);end=datetime(2023,7,7,tzinfo=UTC)
    actual=expected_mnq_context_slots(timeframe,start,end)
    assert json.loads(json.dumps(actual,default=lambda x:x.isoformat()))==golden['calendar']
    args=dict(symbol='MNQ',timeframe=timeframe,instrument_id='future.MNQ',calendar_code='CME_FUTURES',start=start,end=end,
        source_version='immutable-v1',source_manifest='f'*64)
    assert ContextCoverageAccumulator(**args).finalize()==golden['coverage']


@pytest.mark.asyncio
@pytest.mark.parametrize('timeframe,clock',[('15m',True),('1h',False),('1d',False)])
async def test_actual_query_entry_requests_opt_in_fields_without_changing_old_context(timeframe,clock):
    from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
    from ati_shared_sdk.common.market_data.read_semantics import DATABENTO_INTRADAY_CLOCK_FIELD
    client=object.__new__(StudioMarketDataQueryClient)
    client._max_rows=100;client._max_bytes=100000
    captured={}
    class InterceptTransport(Exception):pass
    async def request(method,path,**kwargs):
        captured.update(kwargs['json']);raise InterceptTransport()
    client._request=request
    with pytest.raises(InterceptTransport):
        await client._open_reference_session([('MNQ',timeframe)],start=START,end=END,adjustment_view='raw',
            require_complete_coverage=False,include_context_source=True,pin_source_identity=True,end_exclusive=True)
    assert 'sourceContextSemantics' in captured['fields']
    assert 'aggregationBoundary' in captured['fields']
    assert 'availableAt' in captured['fields']
    assert (DATABENTO_INTRADAY_CLOCK_FIELD in captured['fields']) is clock
    assert captured['pinSourceIdentity'] is True and captured['endExclusive'] is True
