"""Opt-in passive entry observations from *executed* native owners.

No indicator/DSL evaluation, signal mutation, admission or economic calculation.
The default ContextVar is None. These observations are a separate report sidecar,
never part of a signal, order, trade or native calculation identity.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, UTC
import hashlib
import json
import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from ..order_lifecycle import historical_bar_close_time

VERSION = 'native-entry-causal-observation.v1'
MAX_OBSERVATIONS = 100000
MAX_BATCH_ROWS = 10000
_ACTIVE = ContextVar('native_causal_entry_observer', default=None)
REGIME_FIELDS = ('marketRegime','trendDirection','directionalityState','directionalityScore','volatilityState','volatilityScore')
VOLATILITY_FIELDS = ('atr','rangePoints','rangeAtr','bodyAtrRatio','directionalEfficiency')
REGIME_PATHS = {('thresholds','trendEnter'),('thresholds','trendExit')}
VOLATILITY_PATHS = {'minAtrPoints','minRangePoints','minRangeAtr','minBodyAtrRatio','minDirectionalEfficiency'}


def document(value):
    if hasattr(value,'model_dump'):return value.model_dump(mode='json',by_alias=True,exclude_none=True)
    if isinstance(value,datetime):return value.isoformat()
    if isinstance(value,dict):return {key:document(item) for key,item in value.items()}
    if isinstance(value,(list,tuple)):return [document(item) for item in value]
    return deepcopy(value)


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def instant(value):
    result=value if isinstance(value,datetime) else datetime.fromisoformat(str(value).replace('Z','+00:00'))
    if result.tzinfo is None:raise ValueError('CAUSAL_AWARE_TIME_REQUIRED')
    return result.astimezone(UTC)


class Closed(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True)


class CausalAxis(Closed):
    axis: str = Field(min_length=1,max_length=191)
    role: Literal['REGIME_FILTER','VOLATILITY']
    nodeId: str = Field(min_length=1,max_length=191)
    nodeType: Literal['feature.market_regime_classifier','risk.volatility_range_gate']
    nodeConfigHash: str = Field(pattern='^[0-9a-f]{64}$')
    path: tuple[str,...]
    decisionNodeId: str = Field(min_length=1,max_length=191)
    inputAlias: str | None = Field(default=None,max_length=191)

    @model_validator(mode='after')
    def legal_role(self):
        if self.role=='REGIME_FILTER':
            if self.nodeType!='feature.market_regime_classifier' or self.path not in REGIME_PATHS:raise ValueError('CAUSAL_REGISTERED_ROLE_REQUIRED')
        elif self.nodeType!='risk.volatility_range_gate' or len(self.path)!=1 or self.path[0] not in VOLATILITY_PATHS:
            raise ValueError('CAUSAL_REGISTERED_ROLE_REQUIRED')
        return self


class CausalEntrySpec(Closed):
    schemaVersion: Literal['native-entry-causal-observation.v1']=VERSION
    phase: Literal['DEV']
    nativePlanId: str = Field(min_length=1,max_length=191)
    nativePlanHash: str = Field(pattern='^[0-9a-f]{64}$')
    workflowHash: str = Field(pattern='^[0-9a-f]{64}$')
    snapshotHash: str = Field(pattern='^[0-9a-f]{64}$')
    sourceReferencesHash: str = Field(pattern='^[0-9a-f]{64}$')
    executionRequestHash: str = Field(pattern='^[0-9a-f]{64}$')
    startTime: str
    endTime: str
    timeframe: str = Field(min_length=1,max_length=16)
    axes: tuple[CausalAxis,...] = Field(min_length=1,max_length=32)

    @model_validator(mode='after')
    def exact_window(self):
        if instant(self.startTime)>=instant(self.endTime):raise ValueError('CAUSAL_DEV_WINDOW_REQUIRED')
        if len({axis.axis for axis in self.axes})!=len(self.axes):raise ValueError('CAUSAL_DUPLICATE_AXIS')
        if len({axis.decisionNodeId for axis in self.axes})!=1:raise ValueError('CAUSAL_SINGLE_DECISION_OWNER_REQUIRED')
        return self


def request_identity(request):
    # Exact original request; no caller field is ignored or reinterpreted.
    return digest(document(request))


def signal_identity(signal):
    # These are existing native decision fields, not a newly assigned signal ID.
    # Multiple equal candidates are accepted only when all observed facts agree.
    value={key:document(signal.get(key)) for key in ('symbol','action','side','matchedRuleIds','reason','replaySource')}
    value['timestamp']=instant(signal['timestamp']).isoformat()
    return digest(value)


def trade_identity(trade):
    value=document(trade)
    keys=('tradeId','symbol','side','quantity','entryTime','entryPrice','exitTime','exitPrice','pnl','grossPnl','commission','holdingSeconds')
    return {key:value.get(key) for key in keys}


class CausalEntryObserver:
    def __init__(self,spec,*,run_id,workflow,request):
        self.spec=CausalEntrySpec.model_validate(spec)
        self.run_id=run_id
        self.spec_hash=digest(document(self.spec))
        self.start,self.end=instant(self.spec.startTime),instant(self.spec.endTime)
        self.batch_accepted=True
        self.signals={};self.entries={};self.trades={};self.regime_rows={};self.cache_receipts=[];self.cache_owner=None;self.feature_only=False;self.reasons=set();self.final=False
        graph=document(workflow)
        if (digest(graph)!=self.spec.workflowHash or request_identity(request)!=self.spec.executionRequestHash
            or str(getattr(request,'timeframe',None) or document(request).get('timeframe'))!=self.spec.timeframe):
            raise ValueError('CAUSAL_NATIVE_SOURCE_MISMATCH')
        self.nodes={n['nodeId']:n for n in graph['nodes']}
        for axis in self.spec.axes:
            node=self.nodes.get(axis.nodeId);decision=self.nodes.get(axis.decisionNodeId)
            if (not node or node.get('enabled',True) is not True or node['type']!=axis.nodeType
                or digest(node.get('config',{}))!=axis.nodeConfigHash
                or not decision or decision['type']!='decision.signal_rule_engine'):
                raise ValueError('CAUSAL_TYPED_SOURCE_MISMATCH')
            if axis.role=='REGIME_FILTER':
                edges=[edge for edge in graph.get('edges',[]) if edge.get('fromNodeId')==axis.nodeId
                    and edge.get('toNodeId')==axis.decisionNodeId and edge.get('toInputKey')=='features'
                    and edge.get('toInputAlias')==axis.inputAlias and not edge.get('when')]
                if len(edges)!=1:raise ValueError('CAUSAL_DIRECT_FEATURE_BINDING_REQUIRED')
            else:
                edges=graph.get('edges',[])
                decision_edges=[edge for edge in edges if edge.get('fromNodeId')==axis.decisionNodeId
                    and edge.get('toNodeId')==axis.nodeId and edge.get('toInputKey')=='decision' and not edge.get('when')]
                output_edges=[edge for edge in edges if edge.get('fromNodeId')==axis.nodeId
                    and edge.get('toNodeId')==graph.get('outputNodeId') and edge.get('toInputKey')=='decision' and not edge.get('when')]
                source_edges=[edge for edge in edges if edge.get('toNodeId')==axis.nodeId
                    and edge.get('toInputKey')=='bars' and not edge.get('when')]
                if len(decision_edges)!=1 or len(output_edges)!=1 or len(source_edges)!=1:
                    raise ValueError('CAUSAL_EXECUTED_VOLATILITY_PATH_REQUIRED')
                source=self.nodes.get(source_edges[0].get('fromNodeId'))
                profile=graph.get('executionProfile',{})
                if (not source or source.get('type') not in {'source.market_bars','input.market_bars'}
                    or source.get('config',{}).get('symbol')!=profile.get('symbol')
                    or source.get('config',{}).get('timeframe')!=self.spec.timeframe):
                    raise ValueError('CAUSAL_VOLATILITY_PRIMARY_SOURCE_REQUIRED')

    def held(self,reason):self.reasons.add(reason)

    def begin_batch(self,session,count):
        if session is not None and getattr(session,'entry_capacity',None) is not None:
            self.held('CAUSAL_PORTFOLIO_ENTRY_BINDING_UNSUPPORTED')
        pending=getattr(session,'pending_order',None) if session is not None else None
        key=signal_identity(pending.signal) if pending is not None else None
        # Only one original pending entry can outlive the scalar kernel batch.
        self.signals={key:self.signals[key]} if key in self.signals else {}
        self.regime_rows={}
        self.batch_accepted=type(count) is int and 0<=count<=MAX_BATCH_ROWS
        if not self.batch_accepted:self.held('CAUSAL_OBSERVATION_BATCH_BOUND_REQUIRED')

    def _clock(self,row):
        if row.get('is_closed',row.get('isClosed',True)) is not True:raise ValueError('CAUSAL_OPEN_ROW')
        stamp=instant(row.get('timestamp') or row.get('time'))
        available=historical_bar_close_time(row,self.spec.timeframe)
        for name in ('availableAt','revisionAvailableAt'):
            if row.get(name) is not None and instant(row[name])>available:raise ValueError('CAUSAL_LATE_SOURCE_REVISION')
        return {'sourceTimestamp':stamp.isoformat(),'availableAt':available.isoformat(),
            'availabilityBasis':'ORIGINAL_HISTORICAL_BAR_CLOSE'}

    def _put(self,signal,axis,row,values):
        if not (self.start<=instant(signal['timestamp'])<self.end):return
        if row.get('symbol') not in (None,signal.get('symbol')) or row.get('timeframe') not in (None,self.spec.timeframe):raise ValueError('CAUSAL_FEATURE_SCOPE_MISMATCH')
        key=signal_identity(signal)
        if key not in self.signals and len(self.signals)>=MAX_OBSERVATIONS:
            self.held('CAUSAL_OBSERVATION_CAPACITY_EXCEEDED');return
        value={'axis':axis.axis,'role':axis.role,'nodeId':axis.nodeId,'nodeConfigHash':axis.nodeConfigHash,
            **self._clock(row),'values':deepcopy(values)}
        digest(value)  # Non-finite/unsupported values cannot become economic evidence.
        previous=self.signals.setdefault(key,{}).get(axis.axis)
        if previous is not None and previous!=value:
            self.held('CAUSAL_AMBIGUOUS_SIGNAL_OBSERVATION');return
        self.signals[key][axis.axis]=value

    def regime(self,node,primary_rows,context_rows,feature_rows):
        if not self.batch_accepted:return
        node_id=getattr(node,'node_id',None) or document(node).get('nodeId')
        axes=[axis for axis in self.spec.axes if axis.role=='REGIME_FILTER' and axis.nodeId==node_id]
        if not axes:return
        if context_rows:
            self.held('CAUSAL_MULTI_SOURCE_ALIGNMENT_RECEIPT_REQUIRED');return
        if len(primary_rows)>MAX_BATCH_ROWS or len(feature_rows)>MAX_BATCH_ROWS:
            self.held('CAUSAL_OBSERVATION_CAPACITY_EXCEEDED');return
        actual=document(node)
        if digest(actual.get('config',{}))!=axes[0].nodeConfigHash:
            self.held('CAUSAL_EXECUTED_NODE_CONFIGURATION_CHANGED');return
        sources={instant(row['timestamp']):row for row in primary_rows}
        if len(sources)!=len(primary_rows):self.held('CAUSAL_SOURCE_CLOCK_AMBIGUOUS');return
        observed={}
        for row in feature_rows:
            stamp=instant(row['timestamp'])
            if not self.start<=stamp<self.end:continue
            source=sources.get(stamp)
            if source is None: self.held('CAUSAL_ORIGINAL_FEATURE_SOURCE_MISSING');continue
            observed[stamp]={'clock':self._clock(source),'values':{key:row.get(key) for key in REGIME_FIELDS}}
        self.regime_rows[node_id]=observed

    def decision(self,node,signals,feature_rows,feature_sets):
        if not self.batch_accepted:return
        node_id=getattr(node,'node_id',None) or document(node).get('nodeId')
        for axis in self.spec.axes:
            if axis.role!='REGIME_FILTER' or axis.decisionNodeId!=node_id:continue
            rows=(feature_sets or {}).get(axis.inputAlias) if axis.inputAlias is not None else feature_rows
            if not isinstance(rows,list):self.held('CAUSAL_FEATURE_ALIAS_MISSING');continue
            for signal in signals:
                if not self.start<=instant(signal['timestamp'])<self.end:continue
                if str(signal.get('action','')).upper() not in {'BUY','SELL','LONG','SHORT'}:continue
                index=signal.get('barIndex')
                if type(index) is not int or not 0<=index<len(rows):self.held('CAUSAL_FEATURE_ORDINAL_MISSING');continue
                row=rows[index]
                if instant(row['timestamp'])!=instant(signal['timestamp']):self.held('CAUSAL_FEATURE_SIGNAL_CLOCK_MISMATCH');continue
                values={key:row.get(key) for key in REGIME_FIELDS}
                executed=self.regime_rows.get(axis.nodeId,{}).get(instant(row['timestamp']))
                if executed is None or executed['values']!=values:
                    self.held('CAUSAL_EXECUTED_FEATURE_RECEIPT_MISSING');continue
                if values['marketRegime'] not in {'RANGE_LOW_VOL','TREND_LOW_VOL','RANGE_HIGH_VOL','TREND_HIGH_VOL','UNKNOWN'}:
                    self.held('CAUSAL_REGIME_VALUE_MISSING');continue
                self._put(signal,axis,{**row,'availableAt':executed['clock']['availableAt']},values)

    def volatility(self,node,signal,diagnostics,row):
        if not self.batch_accepted:return
        node_id=getattr(node,'node_id',None) or document(node).get('nodeId')
        for axis in self.spec.axes:
            if axis.role=='VOLATILITY' and axis.nodeId==node_id:
                self._put(signal,axis,row,{key:diagnostics.get(key) for key in VOLATILITY_FIELDS})

    def cache_contract(self):
        value=document(self.spec)
        return {key:value[key] for key in ('schemaVersion','phase','nativePlanId','nativePlanHash','snapshotHash',
            'sourceReferencesHash','startTime','endTime','timeframe','axes')}

    def cache_signal_keys(self,signals):
        result={}
        for value in signals:
            if not isinstance(value,dict):continue
            for signal in value.get('_backtestCandidates',[value]):
                if str(signal.get('action') or signal.get('side') or '').upper() not in {'BUY','SELL','LONG','SHORT'}:continue
                if self.start<=instant(signal['timestamp'])<self.end:
                    result[signal_identity(signal)]=signal
        return result

    def cache_facts(self,signals):
        keys=self.cache_signal_keys(signals)
        if self.reasons or any(key not in self.signals or set(self.signals[key])!={a.axis for a in self.spec.axes} for key in keys):
            raise ValueError('CAUSAL_SIGNAL_CACHE_OBSERVATIONS_INCOMPLETE')
        return [{'signalKey':key,'observations':deepcopy(self.signals[key])} for key in sorted(keys)]

    def restore_cache_facts(self,signals,facts):
        keys=self.cache_signal_keys(signals);axes={a.axis:a for a in self.spec.axes}
        if not isinstance(facts,list) or len(facts)!=len(keys) or len({r['signalKey'] for r in facts})!=len(facts):
            raise ValueError('CAUSAL_SIGNAL_CACHE_OBSERVATIONS_INCOMPLETE')
        for record in facts:
            key=record['signalKey'];values=record['observations']
            if key not in keys or set(values)!=set(axes):raise ValueError('CAUSAL_SIGNAL_CACHE_AXIS_MISMATCH')
            for axis,value in values.items():
                spec=axes[axis]
                if (value['nodeId']!=spec.nodeId or value['nodeConfigHash']!=spec.nodeConfigHash or value['role']!=spec.role
                    or instant(value['sourceTimestamp'])!=instant(keys[key]['timestamp'])
                    or instant(value['availableAt'])<instant(value['sourceTimestamp'])):
                    raise ValueError('CAUSAL_SIGNAL_CACHE_SOURCE_MISMATCH')
            self.signals[key]=deepcopy(values)

    def fill(self,position,signal,order_id):
        if self.feature_only:return
        if order_id in self.entries:self.held('CAUSAL_DUPLICATE_NATIVE_ENTRY');return
        facts=self.signals.get(signal_identity(signal))
        if facts is None or set(facts)!={axis.axis for axis in self.spec.axes}:
            self.held('CAUSAL_ENTRY_OBSERVATION_MISSING');return
        if any(instant(value['availableAt'])>instant(position.entry_time) for value in facts.values()):
            self.held('CAUSAL_FUTURE_ENTRY_OBSERVATION');return
        source_key=position.entry_order.get('sourceSignalKey')
        if not isinstance(source_key,str) or not source_key:self.held('CAUSAL_NATIVE_SIGNAL_IDENTITY_MISSING');return
        self.entries[order_id]={'nativeOrderId':order_id,'sourceSignalKey':source_key,'observedSignalKey':signal_identity(signal),
            'sourceTimestamp':instant(signal['timestamp']).isoformat(),
            'entryTime':instant(position.entry_time).isoformat(),'side':position.side,'observations':deepcopy(facts)}

    def close(self,position,trade):
        if self.feature_only:return
        order_id=position.entry_order.get('nativeOrderId');entry=self.entries.get(order_id)
        if entry is None:self.held('CAUSAL_TRADE_ENTRY_BINDING_MISSING');return
        value=trade_identity(trade);tid=value['tradeId']
        if tid in self.trades:self.held('CAUSAL_DUPLICATE_TRADE');return
        if (instant(value['entryTime'])!=instant(entry['entryTime']) or value['side']!=entry['side']):
            self.held('CAUSAL_TRADE_IDENTITY_MISMATCH');return
        if len(self.trades)>=MAX_OBSERVATIONS:self.held('CAUSAL_OBSERVATION_CAPACITY_EXCEEDED');return
        self.trades[tid]={**deepcopy(entry),'tradeId':tid,'tradeEconomicHash':digest(value)}
        if document(trade).get('finalClose',True) is True:self.entries.pop(order_id,None)

    def snapshot(self,full_trades,*,final_chunk):
        expected={trade_identity(trade)['tradeId']:digest(trade_identity(trade)) for trade in full_trades}
        exact=(len(expected)==len(full_trades) and set(expected)==set(self.trades)
            and all(self.trades[key]['tradeEconomicHash']==value for key,value in expected.items()))
        reasons=set(self.reasons)
        if self.feature_only:reasons.add("CAUSAL_FEATURE_CAPTURE_NOT_CANONICAL_DEV")
        if not final_chunk:reasons.add('CAUSAL_EXECUTION_NOT_FINAL')
        if not exact:reasons.add('CAUSAL_FULL_TRADES_COVERAGE_MISSING')
        records=[deepcopy(self.trades[key]) for key in sorted(self.trades)]
        return {'schemaVersion':VERSION,'runId':self.run_id,'spec':document(self.spec),'specHash':self.spec_hash,
            'scope':'DEV_ONLY','state':'HELD' if reasons else 'COMPLETE','reasonCodes':sorted(reasons),
            'records':records,'recordsHash':digest(records),'tradeCount':len(full_trades),'featureCacheReceipts':deepcopy(self.cache_receipts),'featureCacheReceiptsHash':digest(self.cache_receipts),
            'source':'ACTUAL_EXECUTED_FEATURE_SIGNAL_FILL_TRADE_OWNERS','recomputedIndicators':False,
            'identityEffect':'NONE_SIDECAR_ONLY','holdoutRead':False}


@contextmanager
def causal_observation_scope(observer):
    token=_ACTIVE.set(observer)
    try:yield observer
    finally:_ACTIVE.reset(token)


def _observe(method,*args):
    observer=_ACTIVE.get()
    if observer is None:return
    try:getattr(observer,method)(*args)
    except (ValueError,TypeError,KeyError,IndexError,OverflowError):
        # A diagnostic failure must not change fills, fees, exit semantics or
        # convert missing causal evidence into an economic failure.
        observer.held('CAUSAL_OBSERVATION_INVALID')


def observe_executed_regime(node,primary_rows,context_rows,feature_rows):_observe('regime',node,primary_rows,context_rows,feature_rows)

def observe_executed_decision(node,signals,feature_rows,feature_sets):_observe('decision',node,signals,feature_rows,feature_sets)
def observe_executed_volatility(node,signal,diagnostics,row):_observe('volatility',node,signal,diagnostics,row)
def observe_native_entry(position,signal,order_id):_observe('fill',position,signal,order_id)
def observe_native_trade(position,trade):_observe('close',position,trade)


async def observe_native_signal_cache(cache_key,signals,*,computed):
    observer=_ACTIVE.get()
    if observer is None or observer.cache_owner is None or not observer.batch_accepted:return
    try:
        await observer.cache_owner(cache_key,signals,computed=computed)
    except Exception as error:
        # Diagnostic storage/receipt failure cannot alter original economics.
        observer.held(str(error) if isinstance(error,ValueError) else 'CAUSAL_SIGNAL_CACHE_OWNER_UNAVAILABLE')


def begin_native_causal_batch(session,count):_observe('begin_batch',session,count)
