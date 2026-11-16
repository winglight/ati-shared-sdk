import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION
from ati_shared_sdk.common.market_data.references import encode_reference_locator, reference_content_fingerprint
from ati_shared_sdk.common.market_data.registered_read_tail import registered_empty_tail_plan, registered_source_start_limits
from ati_shared_sdk.common.market_data.warmup_prefix import prepare_prefixes, read_prefix, validate_plan

START=datetime(2024,1,1,tzinfo=timezone.utc)
UPPER=START+timedelta(minutes=2)
KEY='SPY|1m'


def manifest():
    return {'startTime':START.isoformat(),'endTime':UPPER.isoformat(),'endExclusive':True,
        'adjustmentView':'raw','sourceIdentityPinned':True,'referencePreparationComplete':True,
        'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION,
        'datasetProfiles':{KEY:{'sourceVersionId':'actual-physical','instrumentId':'actual-instrument'}},
        'sourceDatasetVersions':{KEY:'actual-content'},'sourceManifestHashes':{KEY:'actual-hash'},
        'references':[{'datasetKey':KEY,'checksum':'a'*64,'metadata':{'readSemanticsVersion':BAR_READ_SEMANTICS_VERSION}}]}


def rows():
    return [{'timestamp':START+timedelta(minutes=i),'symbol':'SPY','timeframe':'1m',
        'end':START+timedelta(minutes=i+1),'availableAt':START+timedelta(minutes=i+1),
        'open':10.,'high':12.,'low':9.,'close':11.,'volume':1.,'is_closed':True} for i in range(2)]


class Reader:
    def __init__(self, data):self.data=data; self.calls=[]
    async def iter_bar_batches(self,locator,**kwargs):
        self.calls.append(kwargs)
        if isinstance(self.data,Exception): raise self.data
        yield deepcopy(self.data)


def request():
    return SimpleNamespace(mode='backtest',data_source=SimpleNamespace(type='market_data_service'),
        market_data_adjustment_view='raw',start_time=UPPER,end_time=UPPER+timedelta(hours=1),
        market_data_source_bindings={KEY:{'sourceVersionId':'missing-main','datasetId':'old-main-id'}},
        market_data_warmup_source_bindings={KEY:{'sourceVersionId':'missing-prefix','datasetId':'old-prefix-id',
            'startTime':START.isoformat(),'endTime':UPPER.isoformat()}})


def prepare(data=None):
    client=SimpleNamespace(prepare_references=AsyncMock(return_value=manifest()),
        source_bindings_catalog=AsyncMock(side_effect=AssertionError('catalog must not admit data')))
    reader=Reader(rows() if data is None else data)
    result=asyncio.run(prepare_prefixes(client,reader,request(),[('SPY','1m')],
        {('SPY','1m'):SimpleNamespace(calendar_windows=(),bar_warmup=2)},{}))
    return result[KEY],client,reader


def test_actual_prefix_read_without_registration_preserves_old_annotations():
    item,client,reader=prepare()
    assert item['binding']['sourceVersionId']=='missing-prefix'
    assert item['manifest']['datasetProfiles'][KEY]['sourceVersionId']=='actual-physical'
    assert reader.calls[0]['start']==START and reader.calls[0]['end']==UPPER
    assert reader.calls[0]['source_version']=='actual-content'
    client.source_bindings_catalog.assert_not_called()
    assert len(asyncio.run(read_prefix(reader,KEY,item)))==2


@pytest.mark.parametrize('mutation', ['missing','duplicate','unclosed','late','foreign','bad_price'])
def test_physical_prefix_invalid_rows_still_fail(mutation):
    data=rows()
    if mutation=='missing':data.pop()
    if mutation=='duplicate':data[1]['timestamp']=data[0]['timestamp']
    if mutation=='unclosed':data[0]['is_closed']=False
    if mutation=='late':data[1]['availableAt']=UPPER+timedelta(seconds=1)
    if mutation=='foreign':data[0]['symbol']='QQQ'
    if mutation=='bad_price':data[0]['close']=float('nan')
    with pytest.raises(ValueError):prepare(data)


@pytest.mark.parametrize('error',[PermissionError('denied'),ValueError('payload checksum mismatch'),TimeoutError('unreadable')])
def test_prefix_read_errors_not_converted_to_empty_or_success(error):
    with pytest.raises(type(error), match=str(error)):prepare(error)


def test_prefix_content_and_scoring_overlap_still_rejected():
    item,_,_=prepare()
    changed=deepcopy(item);changed['manifest']['references'][0]['checksum']='b'*64
    with pytest.raises(ValueError,match='identity or completion'):validate_plan(KEY,changed)
    item['firstEvaluationTime']=UPPER.isoformat()
    main={'adjustmentView':'raw','datasetStartTimes':{KEY:(UPPER-timedelta(minutes=1)).isoformat()},'references':[]}
    with pytest.raises(ValueError,match='overlaps'):validate_plan(KEY,item,main)


@pytest.mark.parametrize('bindings',[{KEY:{'datasetId':'old-only'}},{KEY:{'sourceVersionId':'gone'}},{}])
def test_catalog_annotations_never_clip_physical_acquisition(bindings):
    req=request();client=SimpleNamespace(source_bindings_catalog=AsyncMock(side_effect=PermissionError('unused')))
    starts={('SPY','1m'):START};ends={('SPY','1m'):UPPER}
    assert asyncio.run(registered_source_start_limits(client,req,[('SPY','1m')],bindings,sources={}))=={}
    assert asyncio.run(registered_empty_tail_plan(client,req,[('SPY','1m')],starts,ends,bindings))=={}
    assert starts=={('SPY','1m'):START} and ends=={('SPY','1m'):UPPER}
    client.source_bindings_catalog.assert_not_called()

@pytest.mark.parametrize('corrupt',[False,True])
def test_prefix_real_arrow_reader_preserves_checksum(corrupt):
    import hashlib,json
    import pyarrow as pa
    from ati_shared_sdk.common.market_data.read_semantics import BAR_TIMING_FIELDS, BAR_CONTEXT_SOURCE_FIELDS
    from ati_shared_sdk.common.market_data.references import StudioMarketDataReferenceReader
    table=pa.Table.from_pylist(rows()).replace_schema_metadata({
        b'ati.read_semantics':BAR_READ_SEMANTICS_VERSION.encode(),
        b'ati.requested_fields':json.dumps(list(BAR_TIMING_FIELDS)+list(BAR_CONTEXT_SOURCE_FIELDS)).encode()})
    sink=pa.BufferOutputStream()
    with pa.ipc.new_stream(sink,table.schema) as writer:writer.write_table(table)
    payload=sink.getvalue().to_pybytes();checksum=hashlib.sha256(payload).hexdigest()
    frozen=manifest();frozen['references'][0].update(checksum=checksum,
        redisKey='cloud:studio-md:query:payload:'+checksum,rowCount=2)
    pipe=SimpleNamespace(expire=lambda *args:None,execute=AsyncMock(return_value=[True]))
    class Redis:
        async def mget(self,keys):return [payload+b'changed' if corrupt else payload for _ in keys]
        def pipeline(self,**kw):return pipe
    reader=StudioMarketDataReferenceReader(SimpleNamespace(get_client=AsyncMock(return_value=Redis())))
    client=SimpleNamespace(prepare_references=AsyncMock(return_value=frozen))
    run=prepare_prefixes(client,reader,request(),[('SPY','1m')],
        {('SPY','1m'):SimpleNamespace(calendar_windows=(),bar_warmup=2)}, {})
    if corrupt:
        with pytest.raises(ValueError,match='checksum mismatch'):asyncio.run(run)
    else:
        item=asyncio.run(run)[KEY]
        assert len(asyncio.run(read_prefix(reader,KEY,item)))==2

def test_prefix_optional_catalog_identifiers_do_not_block_real_rows():
    req=request();req.market_data_source_bindings={}
    req.market_data_warmup_source_bindings[KEY]={
        'startTime':START.isoformat(),'endTime':UPPER.isoformat()}
    client=SimpleNamespace(prepare_references=AsyncMock(return_value=manifest()))
    result=asyncio.run(prepare_prefixes(client,Reader(rows()),req,[('SPY','1m')],
        {('SPY','1m'):SimpleNamespace(calendar_windows=(),bar_warmup=2)},{}))
    assert result[KEY]['mainBinding']=={}
    assert client.prepare_references.await_args.kwargs['source_bindings']=={KEY:{}}

@pytest.mark.parametrize('field,value', [('timestampConvention','bar_end'),('priceAdjustment','split_adjusted')])
def test_actual_clock_and_price_semantics_remain_required(field,value):
    item,_,_=prepare();item['manifest']['datasetProfiles'][KEY][field]=value
    with pytest.raises(ValueError,match='physical clock or price'):validate_plan(KEY,item)


def test_unknown_clock_cannot_invent_close_and_availability():
    data=rows();data[0].pop('end');data[0].pop('availableAt')
    with pytest.raises(ValueError,match='actual close and availability'):prepare(data)


def test_raw_capable_provider_is_not_mistaken_for_adjusted_physical_rows():
    frozen=manifest();frozen['datasetProfiles'][KEY].update(rawOnly=False,priceAdjustment='none')
    client=SimpleNamespace(prepare_references=AsyncMock(return_value=frozen))
    result=asyncio.run(prepare_prefixes(client,Reader(rows()),request(),[('SPY','1m')],
        {('SPY','1m'):SimpleNamespace(calendar_windows=(),bar_warmup=2)},{}))
    item=result[KEY];item['firstEvaluationTime']=UPPER.isoformat()
    validate_plan(KEY,item,{'adjustmentView':'raw','references':[],
        'datasetStartTimes':{KEY:UPPER.isoformat()},
        'datasetProfiles':{KEY:{'rawOnly':False,'priceAdjustment':'none'}}})
