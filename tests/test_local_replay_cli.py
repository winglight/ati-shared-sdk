from datetime import timedelta
from pathlib import Path
import copy
import json
import asyncio
import pytest
from test_prepared_historical_replay import fixture, run as prepared_run
from ati_shared_sdk.common.market_data.local_files import write_native_bars, utc
from ati_shared_sdk.common.historical_runtime.local_cli import run_local
from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner


def inputs(tmp_path):
    f=fixture('atr');f['workflow']['workflowConfig']['stateful']=False;f['workflow']['workflowConfig']['evaluationMode']='vectorized'
    f['execution']['defaultQuantity']=100
    f['execution']['slippageModel']={'type':'fixed_ticks','ticks':1,'tickSize':.01}
    start=utc(f['selected_at']);end=utc(f['session']['sessionClose']);context=utc(f['warmup_bars'][0]['timestamp'])
    write_native_bars(tmp_path,'QQQ','5m',f['warmup_bars']+f['bars'],{'provider':'SYNTHETIC_TEST_ONLY'})
    return f,dict(workflow=f['workflow'],execution=f['execution'],instrument=f['instrument'],symbol='QQQ',timeframe='5m',start=start,end=end,context_start=context,data_root=tmp_path)


def test_actual_parquet_native_result_and_chunk_equivalence(tmp_path):
    f,a=inputs(tmp_path)
    single=run_local(**a,batch_size=8192)
    chunked=run_local(**a,batch_size=17)
    assert single['origin']=='LOCAL_USER' and single['platformCertified'] is False
    assert single['cloudAuditReceipt'] is None and single['warmup']['scored'] is False
    assert single['warmup']['bars']==500 and single['scoringWindow']['bars']==78
    assert single['nativeResult']['processedBars']==78
    assert single['nativeResult']['tradeEvents']==chunked['nativeResult']['tradeEvents']
    assert single['nativeResult']['tradeMetrics']==chunked['nativeResult']['tradeMetrics']
    assert single['nativeResult']['tradeEvents']
    assert all(utc(t['entryTime'])>=a['start'] for t in single['nativeResult']['tradeEvents'])
    # Same graph, context and economics compared to the established prepared host.
    prepared=prepared_run(f)
    for actual,reference in zip(single['nativeResult']['tradeEvents'],prepared['trades'],strict=True):
        for key in ('entryTime','exitTime','entryPrice','exitPrice','quantity','commission','pnl'):
            assert actual[key]==reference[key]
    assert all(len(file['sha256'])==64 for file in single['source']['files'])


def test_missing_warmup_fails_not_fake_ready(tmp_path):
    _,a=inputs(tmp_path);a['context_start']=a['start']
    with pytest.raises(ValueError,match='warmup'):run_local(**a)


def test_old_files_without_sidecar_are_readable_unknown(tmp_path):
    _,a=inputs(tmp_path)
    next(tmp_path.rglob('.ati-source.json')).unlink()
    result=run_local(**a)
    assert result['source']['providerEvidence']=='UNKNOWN'

@pytest.mark.parametrize('change',['stateful','ML','multi','fees','slip','quantity','point'])
def test_unsupported_never_silently_falls_back(tmp_path,change):
    _,a=inputs(tmp_path)
    if change=='stateful':a['workflow']['workflowConfig']['evaluationMode']='stateful_per_bar'
    if change=='ML':a['workflow']['nodes'][1]['type']='decision.agent_signal'
    if change=='multi':a['workflow']['nodes'].append(copy.deepcopy(a['workflow']['nodes'][0]));a['workflow']['nodes'][-1]['nodeId']='second'
    if change=='fees':a['execution'].pop('feeProfileId')
    if change=='slip':a['execution'].pop('slippageModel')
    if change=='quantity':a['execution']['defaultQuantity']=1.5
    if change=='point':a['instrument']['pointValue']=2
    with pytest.raises(ValueError):run_local(**a)


def test_runner_prefix_identity_and_future_rejected(tmp_path):
    f,a=inputs(tmp_path)
    prefix=[{**bar,'timestamp':utc(bar['timestamp'])} for bar in f['warmup_bars']]
    bars=[{**bar,'timestamp':utc(bar['timestamp'])} for bar in f['bars']]
    for field,value in [('symbol','SPY'),('timeframe','1m'),('timestamp',a['start'])]:
        bad=copy.deepcopy(prefix);bad[-1][field]=value
        runner=HistoricalReplayRunner(run_id='fixture',workflow=f['workflow'],execution=f['execution'],start=a['start'],end=a['end'])
        with pytest.raises(ValueError):asyncio.run(runner.run([bars],total_bars=78,unscored_context=bad))


def test_bar_close_native_fill_supported(tmp_path):
    _,a=inputs(tmp_path);a['execution']['fillModel']='bar_close'
    result=run_local(**a)
    assert result['nativeResult']['processedBars']==78
    assert result['execution']['fillModel']['type']=='bar_close'


def test_stored_symbol_cannot_be_relabelled(tmp_path):
    import pyarrow.parquet as pq
    import pyarrow as pa
    _,a=inputs(tmp_path)
    file=next(tmp_path.rglob('*.parquet'))
    table=pq.read_table(file);index=table.schema.get_field_index('symbol')
    table=table.set_column(index,'symbol',pa.array(['OTHER']*len(table)))
    pq.write_table(table,file)
    with pytest.raises(ValueError,match='stored_bar_identity'):run_local(**a)


def test_cli_actual_command_outputs_local_only_json(tmp_path,monkeypatch,capsys):
    import sys
    from ati_shared_sdk.common.historical_runtime.local_cli import main
    _,a=inputs(tmp_path)
    argv=['local_cli']
    for name in ('workflow','execution','instrument'):
        file=tmp_path/(name+'.json');file.write_text(json.dumps(a[name]));argv+=['--'+name,str(file)]
    for name in ('symbol','timeframe','start','end','context_start','data_root'):
        argv+=['--'+name.replace('_','-'),str(a[name])]
    output=tmp_path/'result.json';argv+=['--output',str(output)]
    monkeypatch.setattr(sys,'argv',argv);main()
    result=json.loads(output.read_text());assert result['origin']=='LOCAL_USER'
    assert result['nativeResult']['processedBars']==78 and result['contract']['eeSpec']
    before=output.read_bytes()
    with pytest.raises(FileExistsError):main()
    assert output.read_bytes()==before and not list(tmp_path.glob('.ati-local-result-*'))


def test_stored_unclosed_bar_cannot_be_promoted(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    _,a=inputs(tmp_path);file=next(tmp_path.rglob('*.parquet'))
    table=pq.read_table(file);table=table.append_column('is_closed',pa.array([False]*len(table)))
    pq.write_table(table,file)
    with pytest.raises(ValueError,match='not_closed'):run_local(**a)


def test_all_native_layouts_frozen_and_extra_symlink_refused(tmp_path):
    import shutil
    _,a=inputs(tmp_path);file=next(tmp_path.rglob('*.parquet'))
    legacy=tmp_path/'bar_5m'/'symbol=QQQ';legacy.mkdir()
    duplicate=legacy/file.name;shutil.copyfile(file,duplicate)
    result=run_local(**a)
    assert {f['path'] for f in result['source']['files'] if f['path'].endswith('.parquet')}=={str(file.relative_to(tmp_path)),str(duplicate.relative_to(tmp_path))}
    duplicate.unlink();duplicate.symlink_to(file)
    with pytest.raises(ValueError,match='symlink'):run_local(**a)


def test_documented_example_is_executable(tmp_path):
    from ati_shared_sdk.common.historical_runtime.local_example import create_example
    folder=tmp_path/'example';window=create_example(folder)
    result=run_local(workflow=json.loads((folder/'workflow.json').read_text()),execution=json.loads((folder/'execution.json').read_text()),instrument=json.loads((folder/'instrument.json').read_text()),symbol=window['symbol'],timeframe=window['timeframe'],start=window['start'],end=window['end'],context_start=window['contextStart'],data_root=folder/'data')
    assert result['nativeResult']['processedBars']==78 and result['warmup']['bars']==500
    with pytest.raises(FileExistsError):create_example(folder)

@pytest.mark.parametrize('field',['start','end','revisionAvailableAt'])
def test_actual_parquet_score_clock_conflict_rejected(tmp_path,field):
    import pyarrow as pa
    import pyarrow.parquet as pq
    _,a=inputs(tmp_path)
    for file in tmp_path.rglob('*.parquet'):
        table=pq.read_table(file)
        values=[stamp.as_py()+timedelta(minutes=10) if stamp.as_py()>=a['start'] else None for stamp in table['timestamp']]
        table=table.append_column(field,pa.array(values,type=pa.timestamp('us',tz='UTC')))
        pq.write_table(table,file)
    with pytest.raises(ValueError,match='bar_(start|end|not_causally)'):run_local(**a)


def test_atomic_output_failure_leaves_no_receipt(tmp_path,monkeypatch,capsys):
    import sys
    import ati_shared_sdk.common.historical_runtime.local_cli as module
    for name in ('workflow','execution','instrument'):(tmp_path/(name+'.json')).write_text('{}')
    argv=['local_cli']
    for name in ('workflow','execution','instrument'):argv+=['--'+name,str(tmp_path/(name+'.json'))]
    for name in ('symbol','timeframe','start','end','context-start','data-root'):argv+=['--'+name,'test']
    output=tmp_path/'result.json';argv+=['--output',str(output)]
    monkeypatch.setattr(sys,'argv',argv)
    monkeypatch.setattr(module,'run_local',lambda **kw:{'origin':'LOCAL_USER','nativeResult':{'processedBars':1}})
    def fail(*a):raise OSError('fixture fsync failure')
    monkeypatch.setattr(module.os,'fsync',fail)
    with pytest.raises(OSError,match='fixture fsync'):module.main()
    assert not output.exists() and not list(tmp_path.glob('.ati-local-result-*'))
    assert not capsys.readouterr().out


def test_nonoverlapping_month_not_part_of_source_identity(tmp_path):
    _,a=inputs(tmp_path)
    first=run_local(**a)
    write_native_bars(tmp_path,'QQQ','5m',[{'timestamp':a['start']-timedelta(days=400),'open':100,'high':101,'low':99,'close':100,'volume':1}],{'provider':'SYNTHETIC_TEST_ONLY'})
    second=run_local(**a)
    assert first['source']==second['source'] and first['identity']==second['identity']


def test_historical_simulation_has_separate_identity_and_native_economic_parity(tmp_path):
    _, args = inputs(tmp_path)
    backtest = run_local(**args)
    simulation = run_local(**args, mode='simulation', batch_size=17)
    assert simulation['taskType'] == 'simulation'
    assert simulation['status'] == 'completed'
    assert simulation['identity'] != backtest['identity']
    assert simulation['platformCertified'] is False and simulation['cloudAuditReceipt'] is None
    assert simulation['nativeResult']['tradeEvents'] == backtest['nativeResult']['tradeEvents']
    assert simulation['nativeResult']['tradeMetrics'] == backtest['nativeResult']['tradeMetrics']
    assert simulation['source'] == backtest['source']
    with pytest.raises(ValueError, match='unsupported_local_task_mode'):
        run_local(**args, mode='live')


def test_source_byte_budget_rejects_without_truncating_native_input(tmp_path):
    _,args=inputs(tmp_path)
    with pytest.raises(ValueError,match='source_byte_budget_exceeded'):
        run_local(**args,max_source_bytes=1)
    with pytest.raises(ValueError,match='positive_source_byte_budget_required'):
        run_local(**args,max_source_bytes=-1)
    ordinary=run_local(**args)
    bounded=run_local(**args,max_source_bytes=128*1024*1024)
    assert ordinary['source']==bounded['source']
    assert ordinary['nativeResult']['tradeEvents']==bounded['nativeResult']['tradeEvents']
