"""Registered zero-origin cumulative signed volume on actual closed bars."""
from collections.abc import Mapping, Sequence
from copy import deepcopy
from math import isfinite

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.feature_frame import parse_utc_timestamp
from .base import IndicatorDefinition, IndicatorKernel, InputPortDefinition, OutputPortDefinition


def _number(value):
    if isinstance(value,bool):raise ValueError('obv requires finite numeric data')
    try:value=float(value)
    except (TypeError,ValueError):raise ValueError('obv requires finite numeric data') from None
    if not isfinite(value):raise ValueError('obv requires finite numeric data')
    return value


class ObvKernel(IndicatorKernel):
    definition=IndicatorDefinition(name='obv',version='1.0.0',title='On-Balance Volume',title_zh='能量潮',
        description='Zero-origin cumulative signed volume: first bar 0; rising close adds volume, falling close subtracts it, equal close adds zero. Preserves state across gaps.',
        description_zh='零起点累计有符号成交量：首根0，收盘上涨加成交量、下跌减成交量、相等不变；跨休市保留状态。',
        category='volume',input_ports=(InputPortDefinition('source',default_ref='bar.close'),
            InputPortDefinition('volume',default_ref='bar.volume'),
            InputPortDefinition('timestamp',data_type='series<string>',default_ref='bar.timestamp')),
        parameters=(),output_ports=(OutputPortDefinition('value',default_alias='obv'),))

    def validate_configuration(self,inputs,parameters):
        if parameters:raise ValueError('obv@1.0.0 accepts no parameters')

    def required_history(self,parameters):
        self.validate_configuration({},parameters)
        return HistoryRequirement.bars(0)

    def catalog_metadata(self):
        return {'statefulness':'partitioned_ordered_state','requiresFixedOrigin':True,
                'preferredNodeType':'feature.computation_transform',
                'checkpointSchema':'obv-state.v1','supportedNodeTypes':['feature.indicator_pack','feature.computation_transform'],
                'availability':{'batch':True,'streaming':True,'streamingMode':'closed_ordered_checkpoint_chunks','rowCardinality':'anchor','clock':'inherit'},
                'calculationContract':{'initialValue':0,'equalCloseContribution':0,'gapPolicy':'preserve_previous_actual_close','invalidBarPolicy':'reject',
                    'workflowRule':'Use registered obv and registered rolling_mean; do not implement cumulative volume/SMA algorithms in graph expressions.'}}

    def compute(self,context,inputs,parameters):
        self.validate_configuration(inputs,parameters)
        for k in ('source','volume','timestamp'):
            if not isinstance(inputs.get(k),Sequence) or isinstance(inputs[k],(str,bytes)) or len(inputs[k])!=len(context.rows):
                raise ValueError('obv input cardinality must match anchor rows')
        if not context.rows:return {'value':[]}
        if any(not isinstance(r,Mapping) for r in context.rows):raise ValueError('obv anchor must be object')
        scope={(str(r.get('symbol','')),str(r.get('timeframe',''))) for r in context.rows}
        if len(scope)!=1:raise ValueError('obv requires one symbol/timeframe partition')
        partition=list(next(iter(scope)));saved=context.replay_state
        state=deepcopy(saved) if saved else {'schemaVersion':'obv-state.v1','partition':partition,'count':0,'previousClose':None,'value':0.0,'lastTimestamp':None}
        if set(state)!={'schemaVersion','partition','count','previousClose','value','lastTimestamp'} or state['schemaVersion']!='obv-state.v1' or state['partition']!=partition:
            raise ValueError('obv checkpoint identity mismatch')
        if type(state['count']) is not int or state['count']<0:raise ValueError('obv checkpoint count invalid')
        state['value']=_number(state['value'])
        if state['count']==0:
            if state['value']!=0 or state['previousClose'] is not None or state['lastTimestamp'] is not None:raise ValueError('obv empty checkpoint invalid')
        else:
            state['previousClose']=_number(state['previousClose'])
            parse_utc_timestamp(state['lastTimestamp'],path='obv.checkpoint')
        values=[]
        for i,row in enumerate(context.rows):
            if any(row[k] is not True for k in ('closed','confirmed','is_closed','isClosed') if k in row):raise ValueError('obv requires closed bars')
            stamp=parse_utc_timestamp(inputs['timestamp'][i],path='obv.timestamp')
            if stamp!=parse_utc_timestamp(row.get('timestamp'),path='obv.anchor'):raise ValueError('obv clock must match anchor')
            if state['lastTimestamp'] is not None and stamp<=parse_utc_timestamp(state['lastTimestamp'],path='obv.lastTimestamp'):raise ValueError('obv bars must be strictly increasing')
            close=_number(inputs['source'][i]);volume=_number(inputs['volume'][i])
            if volume<0:raise ValueError('obv volume must be nonnegative')
            previous=state['previousClose'];delta=0 if previous is None or close==previous else volume if close>previous else -volume
            value=_number(state['value']+delta)
            state.update(count=state['count']+1,previousClose=close,value=value,lastTimestamp=stamp.isoformat())
            values.append(value)
        if saved is not None:saved.clear();saved.update(state)
        return {'value':values}


KERNEL=ObvKernel()
