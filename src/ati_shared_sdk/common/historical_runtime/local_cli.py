"""Explicit LOCAL_USER Parquet replay through the existing historical kernel.

Not a Cloud Study/Audit receipt, RESEARCH_COMPUTE executor, or broker interface.
"""
from __future__ import annotations
import argparse
import asyncio
from datetime import timedelta
import hashlib
import json
import math
from pathlib import Path
import os
import tempfile
from .runner import HistoricalReplayRunner
from .models import HistoricalExecutionConfig
from .prepared import history_requirements, _bars, engine_digest
from .instrument_context import with_frozen_instrument
from .contract_resolution import resolve_historical_exit, resolve_historical_risk
from .prices import execution_price_increment
from ..history_requirements import HistoryCoveragePlanner
from ..workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ..workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ..execution_templates import resolve_fee_profile
from ..execution_feedback import has_execution_feedback
from ..pricing_defaults import resolve_index_future_point_value
from ..market_data.storage import HistoricalDataProvider, LocalDataIndexer, _parse_time_range, _infer_parquet_time_range
from ..market_data.local_files import symbol_token, timeframe_token, utc
from ..risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_SCOPES, RUNTIME_RISK_CONTEXT_REQUIREMENTS
from .prepared import _PREPARED_RISK_CONTEXT

SUPPORTED_NODES = {"source.market_bars", "input.market_bars", "feature.indicator_pack",
                   "decision.signal_rule_engine", "execution.trade_signal_batch"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def validate(workflow, execution, instrument, symbol, timeframe):
    if not isinstance(workflow.get('runtimeSpecs'), dict) or not {'riskSpec','eeSpec'} <= set(workflow['runtimeSpecs']):
        raise ValueError('explicit_risk_and_ee_specs_required')
    model = StrategyStudioWorkflowDefinition.model_validate(workflow)
    if (model.execution_profile.symbol != symbol or model.execution_profile.timeframe != timeframe
            or model.workflow_config.evaluation_mode not in {None,'vectorized'}
            or model.workflow_config.stateful is True or has_execution_feedback(model)):
        raise ValueError('unsupported_workflow_identity_or_stateful_context')
    if any(not node.enabled or node.type not in SUPPORTED_NODES for node in model.nodes):
        raise ValueError('unsupported_local_cli_node_no_ML_stateful_or_external_sources')
    sources = [node for node in model.nodes if node.type in {'source.market_bars','input.market_bars'}]
    if len(sources) != 1 or sources[0].config.get('symbol',symbol) != symbol or sources[0].config.get('timeframe',timeframe) != timeframe:
        raise ValueError('single_explicit_source_required')
    subscriptions = workflow.get('dataSubscriptionSpec',{}).get('subscriptions',[]) + workflow.get('executionProfile',{}).get('subscriptionTargets',[])
    if any(item.get('symbol') != symbol or item.get('timeframe') != timeframe or item.get('stream','bars') != 'bars' for item in subscriptions):
        raise ValueError('unsupported_subscription_identity')
    universe = workflow.get('universeSpec',{}).get('symbols',[])
    if universe and universe != [symbol]:
        raise ValueError('unsupported_multi_asset_universe')
    required = {'initialCash','defaultQuantity','feeProfileId','commissionModel','slippageModel','fillModel','flattenAtEnd'}
    if not required <= set(execution):
        raise ValueError('explicit_execution_cost_quantity_and_fill_required')
    allowed = required | {'currency','commissionPerContract','researchQuantity','allowPyramiding','maxHoldingBars',
                          'hardLimits','intradayFlatPolicy','strategyEntryPriceBounds','strategyEntryGeometry','strategyEntryCountLimit','strategySessionClose',
                          'strategyNextOpenSchedule'}
    if set(execution) - allowed:
        raise ValueError('unsupported_execution_field')
    cash=execution['initialCash']
    if isinstance(cash,bool) or not isinstance(cash,(int,float)) or not math.isfinite(cash) or cash<=0:
        raise ValueError('finite_positive_initial_cash_required')
    quantity=execution['defaultQuantity']
    if (isinstance(quantity,bool) or not isinstance(quantity,(int,float))
            or not math.isfinite(quantity) or quantity<=0 or float(quantity)%1):
        raise ValueError('positive_integer_quantity_required')
    if execution['commissionModel'] != 'IBKR_DEFAULT' or not execution['feeProfileId']:
        raise ValueError('explicit_native_fee_profile_required')
    resolve_fee_profile(execution['feeProfileId'])
    slip=execution['slippageModel']
    if not isinstance(slip,dict) or set(slip) != {'type','ticks','tickSize'} or slip['type']!='fixed_ticks':
        raise ValueError('explicit_fixed_tick_slippage_required')
    execution_values=dict(execution)
    if isinstance(execution_values['fillModel'],str):
        execution_values['fillModel']={'type':execution_values['fillModel']}
    validated_execution=HistoricalExecutionConfig.model_validate(execution_values)
    if validated_execution.currency!='USD' or not math.isfinite(slip['ticks']) or slip['ticks']<0:
        raise ValueError('unsupported_currency_or_nonfinite_slippage')
    override=execution.get('commissionPerContract')
    if override is not None and (isinstance(override,bool) or not isinstance(override,(int,float)) or not math.isfinite(override) or override<0):
        raise ValueError('invalid_commission_override')
    if validated_execution.fill_model.type not in {'next_bar_open','bar_close'} or not validated_execution.flatten_at_end or validated_execution.allow_pyramiding:
        raise ValueError('unsupported_fill_or_open_final_position')
    if instrument.get('symbol') != symbol or instrument.get('currency')!='USD':
        raise ValueError('explicit_instrument_identity_required')
    asset=instrument.get('assetClass')
    if asset in {'equity','etf'}:
        if instrument.get('pointValue')!=1:
            raise ValueError('equity_point_value_must_be_one')
    elif asset=='future':
        native=resolve_index_future_point_value(symbol)
        if native is None or instrument.get('pointValue')!=native or instrument.get('tickSize')!=execution_price_increment(symbol):
            raise ValueError('unsupported_or_mismatched_native_future_instrument')
    else:
        raise ValueError('unsupported_asset_class')
    tick=instrument.get('tickSize')
    if isinstance(tick,bool) or not isinstance(tick,(float,int)) or not math.isfinite(tick) or tick<=0 or slip['tickSize']!=tick:
        raise ValueError('instrument_and_slippage_tick_must_match')
    risk=resolve_historical_risk(model)
    for scope,rules in risk.get('rules',{}).items():
        for rule in rules:
            if rule.get('enabled') is not False and (rule.get('action','block') != 'block' or scope not in SUPPORTED_RUNTIME_RISK_RULE_SCOPES.get(rule.get('type'),frozenset()) or not RUNTIME_RISK_CONTEXT_REQUIREMENTS.get(rule.get('type'),frozenset({'unknown'})).issubset(_PREPARED_RISK_CONTEXT)):
                raise ValueError('unsupported_local_risk_context')
    effective_ee = resolve_historical_exit(model)
    if validated_execution.strategyEntryGeometry is not None:
        from ati_shared_sdk.common.strategy_execution import validate_strategy_entry_geometry_ee
        if validated_execution.strategyEntryGeometry.openingRangeProtection is not None and timeframe != "1m":
            raise ValueError("opening_range_protection_requires_single_1m_next_open")
        validate_strategy_entry_geometry_ee(effective_ee, validated_execution.strategyEntryGeometry)
    if any(issue.severity=='error' for issue in StrategyStudioWorkflowEngine().validate(model)):
        raise ValueError('invalid_workflow')
    return model


def source_snapshot(root, symbol, timeframe, start=None, end=None, *, max_bytes=None):
    import pyarrow as pa
    import pyarrow.parquet as pq
    base=root/('bar_'+timeframe)
    candidates=(base/symbol,base/('symbol='+symbol))
    if root.is_symlink() or base.is_symlink() or any(directory.is_symlink() for directory in candidates):
        raise ValueError('source_symlink_not_supported')
    files=[]
    total_bytes=0
    for directory in candidates:
        if not directory.exists():continue
        if not directory.is_dir():raise ValueError('invalid_source_directory')
        for parent,dirs,names in os.walk(directory,followlinks=False,onerror=lambda error: (_ for _ in ()).throw(error)):
            if any((Path(parent)/name).is_symlink() for name in dirs):raise ValueError('source_symlink_not_supported')
            for name in sorted(names):
                if not name.endswith('.parquet') and name!='.ati-source.json':continue
                path=Path(parent)/name
                if path.is_symlink():raise ValueError('source_symlink_not_supported')
                if name.endswith('.parquet'):
                    first,last=_parse_time_range(path.stem)
                    if first is None or last is None:
                        first,last=_infer_parquet_time_range(path)
                    # Exact native reader candidate filtering, with unknown bounds included.
                    if (start is not None and last is not None and last<start) or (end is not None and first is not None and first>end):
                        continue
                    schema=pq.ParquetFile(path).schema_arrow
                    field=schema.field('timestamp')
                    if not pa.types.is_timestamp(field.type) or field.type.tz is None:
                        raise ValueError('source_timestamp_timezone_required')
                size=path.stat().st_size
                total_bytes+=size
                if max_bytes is not None and total_bytes>max_bytes:
                    raise ValueError("source_byte_budget_exceeded")
                sha=hashlib.sha256()
                with path.open('rb') as stream:
                    for block in iter(lambda:stream.read(1024*1024),b''):sha.update(block)
                files.append({'path':str(path.relative_to(root)),'sha256':sha.hexdigest(),'bytes':path.stat().st_size})
    if not any(f['path'].endswith('.parquet') for f in files):raise ValueError('local_data_unavailable')
    # Both layouts are consumed by the native reader; freeze both, without a new registry.
    return sorted(files,key=lambda file:file['path'])


@with_frozen_instrument
def run_local(*, workflow, execution, instrument, symbol, timeframe, start, end, context_start, data_root, batch_size=2048, mode="backtest", max_source_bytes=None):
    if mode not in {"backtest", "simulation"}:
        raise ValueError("unsupported_local_task_mode")
    if max_source_bytes is not None and (isinstance(max_source_bytes,bool) or not isinstance(max_source_bytes,int) or max_source_bytes<=0):
        raise ValueError("positive_source_byte_budget_required")
    symbol=symbol_token(symbol);timeframe=timeframe_token(timeframe)
    start,end,context_start=utc(start),utc(end),utc(context_start)
    if not context_start<=start<end or not 1<=batch_size<=8192:
        raise ValueError('invalid_context_or_scoring_window')
    model=validate(workflow,execution,instrument,symbol,timeframe)
    root=Path(data_root).absolute()
    before=source_snapshot(root,symbol,timeframe,context_start,end,max_bytes=max_source_bytes)
    provider=HistoricalDataProvider(root,indexer=LocalDataIndexer(root))
    rows=asyncio.run(provider.fetch_bars(symbol,timeframe,start=context_start,end=end))
    step=timedelta(seconds=HistoricalReplayRunner._timeframe_seconds(timeframe))
    normalized=[]
    for row in rows:
        if ('symbol' in row and row['symbol'] != symbol) or ('timeframe' in row and timeframe_token(row['timeframe']) != timeframe):
            raise ValueError('stored_bar_identity_mismatch')
        if 'is_closed' in row and row['is_closed'] is not True:
            raise ValueError('stored_bar_not_closed')
        stamp=utc(row['timestamp'])
        if context_start<=stamp<end:
            if stamp+step>end:raise ValueError('scoring_end_cuts_unclosed_bar')
            normalized.append({**row,'timestamp':stamp,'timeframe':timeframe,'symbol':symbol,'is_closed':True})
    normalized=_bars(normalized)
    prefix=[bar for bar in normalized if bar['timestamp']<start]
    score=[bar for bar in normalized if start<=bar['timestamp']<end]
    if not score:raise ValueError('no_scored_bars')
    if any(bar['timestamp']+step>start for bar in prefix):raise ValueError('warmup_leaks_into_scored_window')
    coverage={key:HistoryCoveragePlanner().first_evaluation(normalized,requirement,start).as_dict()
              for key,requirement in history_requirements(model).items()}
    if any(not report['ready'] for report in coverage.values()):raise ValueError('insufficient_causal_warmup')
    if source_snapshot(root,symbol,timeframe,context_start,end,max_bytes=max_source_bytes)!=before:raise ValueError('local_source_changed_during_read')
    identity=digest({'workflow':workflow,'execution':execution,'instrument':instrument,'files':before,
                     'start':start,'end':end,'contextStart':context_start})
    if mode == 'simulation':
        identity=digest({'replayIdentity':identity,'mode':mode})
    runner=HistoricalReplayRunner(run_id='local-user-'+identity[:24],workflow=model,execution=execution,start=start,end=end)
    runner._historical_execution_mode = mode
    pages=[score[offset:offset+batch_size] for offset in range(0,len(score),batch_size)]
    result=asyncio.run(runner.run(pages,total_bars=len(score),unscored_context=prefix))
    if any(float(trade['quantity'])%1 for trade in result['tradeEvents']):raise ValueError('fractional_execution_quantity_not_supported')
    return {'schemaVersion':'ati-local-user-replay.v1','origin':'LOCAL_USER','taskType':mode,'status':'completed','platformCertified':False,
            'cloudAuditReceipt':None,'identity':identity,'engineDigest':engine_digest(),
            'source':{'kind':'local_parquet','files':before,'providerEvidence':'present_unverified' if any(f['path'].endswith('.ati-source.json') for f in before) else 'UNKNOWN',
                      'coverage':'observed_bars_not_calendar_completeness','sourceRevisionAsOf':'UNKNOWN'},
            'scoringWindow':{'start':start.isoformat(),'endExclusive':end.isoformat(),'bars':len(score)},
            'warmup':{'contextStart':context_start.isoformat(),'actualFirst':prefix[0]['timestamp'].isoformat() if prefix else None,
                      'bars':len(prefix),'scored':False,'coverage':coverage},
            'contract':{'workflowHash':digest(workflow),'riskSpec':workflow['runtimeSpecs']['riskSpec'],'eeSpec':workflow['runtimeSpecs']['eeSpec']},
            'execution':runner.request.execution.model_dump(mode='json',by_alias=True),
            'instrument':instrument,'nativeResult':result}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('workflow','execution','instrument','symbol','timeframe','start','end','context-start','data-root','output'):
        parser.add_argument('--'+name,required=True)
    parser.add_argument('--batch-size',type=int,default=2048)
    parser.add_argument('--max-source-bytes',type=int,default=None,help='Optional positive budget over candidate source files; exceeding it fails without truncating data.')
    parser.add_argument('--mode',choices=('backtest','simulation'),default='backtest',
        help='Historical bar replay only; simulation does not contact a broker or place orders.')
    args=parser.parse_args()
    result=run_local(workflow=json.loads(Path(args.workflow).read_text()),execution=json.loads(Path(args.execution).read_text()),
        instrument=json.loads(Path(args.instrument).read_text()),symbol=args.symbol,timeframe=args.timeframe,
        start=args.start,end=args.end,context_start=args.context_start,data_root=args.data_root,batch_size=args.batch_size,mode=args.mode,max_source_bytes=args.max_source_bytes)
    target=Path(args.output)
    # Publish complete JSON without overwriting prior evidence or leaving a partial receipt.
    payload=json.dumps(result,ensure_ascii=False,indent=2)
    fd,temporary=tempfile.mkstemp(prefix='.ati-local-result-',dir=target.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            stream.write(payload);stream.flush();os.fsync(stream.fileno())
        os.link(temporary,target)
    finally:
        os.unlink(temporary)
    print(json.dumps({'origin':'LOCAL_USER','output':str(target),'processedBars':result['nativeResult']['processedBars']}))


if __name__=='__main__':main()
