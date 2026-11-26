"""Typed native ledger context affects transitions, never inferred from signals."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest
from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template
from ati_shared_sdk.common.execution_position_context import ExecutionPositionContextSnapshot, EXECUTION_POSITION_INPUT_KEY
from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, WorkflowExecutionContext


def workflow():
    d=preview_rule_idea_template('rule.first_applied_entry_cycle','1',dict(symbol='MNQ',timeframe='5m',
        timezone='America/New_York',lookbackBars=1,threshold=0.,stopPoints=80.,takeProfitRR=.5))['definition']
    node=next(n for n in d['nodes'] if n['nodeId']=='appliedCycle')
    node['config']={'version':'feature_state_machine.v1','executionPositionContext':'native_flat_pending.v1',
        'partitionBy':['symbol'],'orderBy':'timestamp','evaluation':{'trigger':'bar_close','transitionPolicy':'first_match','assignments':'simultaneous','nullConditionPolicy':'false'},
        'machines':[{'id':'cycle','initialState':'ARMED','transitions':[
            {'id':'consume','from':'ARMED','to':'USED','when':'executionIsFlat and not executionPendingEntry and not executionPendingExit and close < open'}]}],
        'exports':{'eligible':"machine.cycle.state == 'USED'"}}
    return StrategyStudioWorkflowDefinition.model_validate(d)


@pytest.mark.asyncio
@pytest.mark.parametrize('field_mode, archive_evidence, following_bar, expected', [
    ('null', 'coverage', False, True), ('missing', 'coverage', False, True), ('true', None, False, True),
    ('false', 'coverage', False, False), ('conflict', 'coverage', False, False), ('null', None, False, False),
    ('bad_end', 'coverage', False, False),
    ('missing', None, True, True), ('null', None, True, True),
    ('false', None, True, False), ('conflict', None, True, False),
    ('bad_end', None, True, False), ('bad_boundary', None, True, False), ('bad_label', None, True, False),
    ('missing', 'selection', False, True), ('false', 'selection', False, False),
])
async def test_archived_arrow_bar_reaches_the_position_machine(field_mode, archive_evidence, following_bar, expected):
    import hashlib
    import json
    import pyarrow as pa
    from ati_shared_sdk.common.market_data.observed_coverage import ObservedCoverageAccumulator
    from ati_shared_sdk.common.market_data.preparation import HistoricalMarketDataPipeline
    from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
    from ati_shared_sdk.common.market_data.read_semantics import BAR_READ_SEMANTICS_VERSION, BAR_TIMING_FIELDS
    from ati_shared_sdk.common.market_data.references import StudioMarketDataReferenceReader, decode_reference_locator, encode_reference_locator

    w = workflow()
    boundary = datetime(2026, 9, 1, tzinfo=UTC)
    step = timedelta(minutes=5)
    prior, close = boundary - step, boundary + step
    timestamps = (prior, boundary, close) if following_bar else (prior, boundary)
    records = [dict(symbol='MNQ', timeframe='5m', timestamp=stamp, open=101., high=102., low=99., close=100., volume=1.)
               for stamp in timestamps]
    records[0].update(end=boundary, availableAt=boundary, isClosed=True)
    if field_mode == 'true':
        records[1]['isClosed'] = True
    elif field_mode == 'false':
        records[1]['isClosed'] = False
    elif field_mode == 'conflict':
        records[0]['closed'] = None
        records[1].update(isClosed=True, closed=False)
    elif field_mode == 'bad_end':
        records[1]['end'] = close + step
    elif field_mode == 'bad_boundary':
        records[0]['aggregationBoundary'] = None
        records[1]['aggregationBoundary'] = close + step
    elif field_mode == 'bad_label':
        records[0]['barTimeSemantics'] = None
        records[1]['barTimeSemantics'] = 'trade_date_label'

    table = pa.Table.from_pylist(records)
    if field_mode == 'missing':
        table = table.drop(['end', 'availableAt', 'isClosed'])
    table = table.replace_schema_metadata({b'ati.read_semantics': BAR_READ_SEMANTICS_VERSION.encode(),
        b'ati.requested_fields': json.dumps(['timestamp', *BAR_TIMING_FIELDS]).encode()})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    payload = sink.getvalue().to_pybytes()
    checksum = hashlib.sha256(payload).hexdigest()
    coverage = ObservedCoverageAccumulator(symbol='MNQ', timeframe='5m', start=prior, end=close)
    coverage.add_timestamps([prior, boundary])
    source_end = close if following_bar else close - timedelta(microseconds=1)
    manifest = {'readSemanticsVersion': BAR_READ_SEMANTICS_VERSION, 'referencePreparationComplete': True,
                'endExclusive': False, 'datasetEndTimes': {'MNQ|5m': source_end.isoformat()},
                'references': [{'datasetKey': 'MNQ|5m', 'checksum': checksum, 'rowCount': len(records),
                    'redisKey': 'cloud:studio-md:query:payload:' + checksum,
                    'metadata': {'readSemanticsVersion': BAR_READ_SEMANTICS_VERSION,
                                 'chunkStartTime': prior.isoformat(), 'chunkEndTime': timestamps[-1].isoformat()}}]}
    if archive_evidence == 'coverage':
        manifest['nativeObservedBarCoverage'] = [coverage.finalize()]
    redis = SimpleNamespace(mget=AsyncMock(return_value=[payload]),
                            pipeline=MagicMock(return_value=SimpleNamespace(expire=MagicMock(), execute=AsyncMock())))
    reader = StudioMarketDataReferenceReader(SimpleNamespace(get_client=AsyncMock(return_value=redis)))
    client = None
    if archive_evidence == 'selection':
        client = StudioMarketDataQueryClient(service_secret='fixture')
        client._request = AsyncMock(side_effect=[
            {'sessionId': 'fixture', 'cursor': 'first', 'readSemanticsVersion': BAR_READ_SEMANTICS_VERSION},
            {**manifest['references'][0], 'chunkId': 'first', 'done': True},
            {},
            {},
        ])
    pipeline = HistoricalMarketDataPipeline(query_client=client, cache_reader=reader)
    request = SimpleNamespace(workflow_snapshot=w, market_data_snapshot_locator=encode_reference_locator(manifest),
                              symbols=['MNQ'], timeframe='5m')
    if client is not None:
        request.start_time, request.end_time = prior, source_end
        request.execution = SimpleNamespace()
        request.market_data_snapshot_locator = None
        locator = await pipeline.prepare(request, [('MNQ', '5m')], require_complete_coverage=False)
        prepared = decode_reference_locator(locator)
        selected = datetime.fromisoformat(prepared['referenceSelectionStartedAtByDataset']['MNQ|5m'])
        assert close <= selected
    rows = await pipeline.fetch_bars(request, 'MNQ', '5m', start=prior, end=boundary)
    assert [row['timestamp'] for row in rows] == [prior, boundary]
    bar = rows[-1]
    if following_bar:
        full_rows = await pipeline.fetch_bars(request, 'MNQ', '5m', start=prior, end=close)
        assert bar == full_rows[1]
    snapshot = ExecutionPositionContextSnapshot.from_owner(workflow_hash=execution_feedback_workflow_hash(w),
        symbol='MNQ', timeframe='5m', bar=bar, position=SimpleNamespace(quantity=1., side='LONG'),
        pending_entry=None, pending_exit=None)
    context = WorkflowExecutionContext(workflow=w, inputs={'bar': bar, EXECUTION_POSITION_INPUT_KEY: snapshot},
                                      variables={'runtimeMode': 'backtest', 'symbol': 'MNQ', 'timeframe': '5m'})
    node = next(n for n in w.nodes if n.node_id == 'appliedCycle')
    call = StrategyStudioWorkflowEngine()._execute_feature_state_machine(node,
        {'features': {'type': 'feature_set', 'data': {'featureRows': [bar], 'latest': bar}}}, context)
    if expected:
        result = await call
        assert result['data']['latest']['executionQuantity'] == 1.
        assert result['data']['latest']['executionBarEndEpoch'] == close.timestamp()
    else:
        with pytest.raises(ValueError, match='^execution_position_closed_bar_required$'):
            await call


@pytest.mark.parametrize('state',['flat','held','pending_entry','pending_exit','serialized','wrong_symbol','wrong_tf','wrong_clock','paper','old_rows','unclosed','row_wrong_tf','missing','null','conflicting','nullable_alias'])
def test_current_native_snapshot_is_verified_and_reserved_fields_cannot_be_spoofed(state):
    w=workflow();node=next(n for n in w.nodes if n.node_id=='appliedCycle')
    stamp='2025-10-01T14:45:00+00:00'
    row=dict(symbol='MNQ',timeframe='5m',timestamp=stamp,end='2025-10-01T14:50:00+00:00',
        open=101.,high=102.,low=99.,close=100.,volume=1.,executionIsFlat=True,
        executionQuantity=0.,executionPendingEntry=False,executionPendingExit=False,is_closed=True)
    if state=='unclosed':row['is_closed']=False
    if state=='missing':row.pop('is_closed')
    if state=='null':row['is_closed']=None
    if state=='conflicting':row['closed']=False
    if state=='nullable_alias':row['isClosed']=None
    if state=='row_wrong_tf':row['timeframe']='15m'
    snapshot=ExecutionPositionContextSnapshot(execution_feedback_workflow_hash(w),
        'MES' if state=='wrong_symbol' else 'MNQ','15m' if state=='wrong_tf' else '5m',
        '2025-10-01T14:40:00+00:00' if state=='wrong_clock' else stamp,
        1. if state=='held' else 0.,'long' if state=='held' else None,
        'pending' if state=='pending_entry' else None,'exit' if state=='pending_exit' else None)
    context=WorkflowExecutionContext(workflow=w,inputs={'bar':row,EXECUTION_POSITION_INPUT_KEY:
        {'quantity':0} if state=='serialized' else snapshot},variables={'runtimeMode':'paper' if state=='paper' else 'backtest','symbol':'MNQ','timeframe':'5m'})
    rows=[{**row,'timestamp':'2025-10-01T14:40:00+00:00'},row] if state=='old_rows' else [row]
    call=StrategyStudioWorkflowEngine()._execute_feature_state_machine(node,{'features':{'type':'feature_set','data':{'featureRows':rows,'latest':row}}},context)
    if state in {'missing','null','unclosed','conflicting'}:
        with pytest.raises(ValueError,match='^execution_position_closed_bar_required$'):asyncio.run(call)
    elif state in {'serialized','wrong_symbol','wrong_tf','wrong_clock','paper','old_rows','row_wrong_tf'}:
        with pytest.raises(ValueError,match='execution_position_'):asyncio.run(call)
    else:
        result=asyncio.run(call)
        assert result['data']['latest']['eligible'] is (state in {'flat', 'nullable_alias'})
        assert result['data']['latest']['executionQuantity']==(1. if state=='held' else 0.)


def test_optional_contract_is_hashed_and_unknown_modes_rejected():
    from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config
    cfg=next(n.config for n in workflow().nodes if n.node_id=='appliedCycle')
    old=deepcopy(cfg);old.pop('executionPositionContext')
    assert compile_state_machine_config(cfg).config_hash != compile_state_machine_config(old).config_hash
    with pytest.raises(ValueError):compile_state_machine_config({**cfg,'executionPositionContext':'serialized'})


@pytest.mark.parametrize('stamp,clock', [('2025-03-09T06:55:00+00:00','03:00:00'),('2025-11-02T05:55:00+00:00','01:00:00'),('2025-11-02T06:55:00+00:00','02:00:00')])
def test_provider_clock_uses_real_elapsed_bar_end_across_missing_and_repeated_dst_hours(stamp,clock):
    from ati_shared_sdk.common.execution_position_context import execution_position_feature_row
    snapshot=ExecutionPositionContextSnapshot('workflow','MES','5m',stamp,0.,None,None,None)
    row=execution_position_feature_row(snapshot,timezone='America/New_York')
    assert row['executionBarCloseTime']==clock
    assert row['executionBarEndEpoch']-row['executionTimestampEpoch']==300


def test_direct_prepared_scan_cannot_silently_treat_missing_provider_as_false_or_trust_serialized_rows():
    from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine
    cfg=next(n.config for n in workflow().nodes if n.node_id=='appliedCycle')
    row=dict(symbol='MNQ',timeframe='5m',timestamp='2025-10-01T14:45:00Z',open=101.,high=102.,low=99.,close=100.,volume=1.,
        executionIsFlat=True,executionPendingEntry=False,executionPendingExit=False)
    for provider in (None,{'quantity':0.}):
        with pytest.raises(ValueError,match='execution_position_provider_unavailable'):
            scan_state_machine([row],cfg,execution_position_context=provider)
