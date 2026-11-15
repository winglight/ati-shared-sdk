"""Opt-in Pine RMA(TR,true), preserving the previous actual close across gaps.

Only the reusable arithmetic reducer is imported from the source contract module.
No source-specific strategy identity, bracket, quantity or execution policy applies.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import hashlib
import json

from ati_shared_sdk.common.source_execution_contract import PineAtrState
from .factory import numeric_series
from .base import (IndicatorDefinition, IndicatorKernel, InputPortDefinition,
                   OutputPortDefinition, ParameterDefinition,
                   validate_and_materialize_parameters)


class PineAtrKernel(IndicatorKernel):
    definition = IndicatorDefinition(
        name='pine_atr', version='1.0.0', title='Pine True-Range ATR', title_zh='Pine真实波幅ATR',
        description='Wilder RMA of TR(true), seeded by length actual bars; previous close survives session gaps. No synthetic bars or calendar prerequisite. Distinct from legacy atr@1.0.0 gap policy.',
        description_zh='真实观测K线的TR(true)经Wilder RMA平滑；前收盘跨休市保留，不造K线或增加日历准入。与旧atr版本跳空策略明确区分。',
        category='volatility',
        input_ports=(InputPortDefinition('high', default_ref='bar.high'),
                     InputPortDefinition('low', default_ref='bar.low'),
                     InputPortDefinition('close', default_ref='bar.close'),
                     InputPortDefinition('timestamp', data_type='series<string>', default_ref='bar.timestamp')),
        parameters=(ParameterDefinition('length','integer',14,minimum=1,unit='bars'),),
        output_ports=(OutputPortDefinition('value',default_alias='pineAtr14'),))

    def validate_configuration(self, inputs, parameters):
        validate_and_materialize_parameters(self.definition, parameters, apply_defaults=True)

    def catalog_metadata(self):
        return {'statefulness':'partitioned_ordered_state', 'requiresFixedOrigin':True,
                'preferredNodeType':'feature.computation_transform',
                'checkpointSchema':'pine-atr-state.v1',
                'supportedNodeTypes':['feature.indicator_pack','feature.computation_transform'],
                'availability':{'batch':True,'streaming':True,
                                'streamingMode':'closed_ordered_checkpoint_chunks',
                                'rowCardinality':'anchor','clock':'inherit'},
                'calculationContract':{'trueRange':'max(high-low,abs(high-previousClose),abs(low-previousClose))',
                    'initialTrueRange':'high-low','seed':'SMA of first length observed true ranges',
                    'recurrence':'(1/length)*TR + (1-1/length)*previousATR',
                    'gapPolicy':'preserve_previous_actual_close','invalidBarPolicy':'reject',
                    'workflowRule':'Use this registered kernel; do not expand ATR/RMA into graph expressions.'}}

    def compute(self, context, inputs, parameters):
        params=validate_and_materialize_parameters(self.definition,parameters,apply_defaults=True)
        length=params['length']
        for name in ('high','low','close','timestamp'):
            if not isinstance(inputs.get(name),Sequence) or isinstance(inputs[name],(str,bytes)) or len(inputs[name])!=len(context.rows):
                raise ValueError('pine_atr input cardinality must match anchor rows')
        if any(not isinstance(r,Mapping) for r in context.rows):raise ValueError('pine_atr anchor must be an object')
        scope={(str(r.get('symbol','')),str(r.get('timeframe',''))) for r in context.rows}
        if len(scope)>1:
            raise ValueError('pine_atr requires one symbol/timeframe partition')
        identity_payload={'kernel':'pine_atr@1.0.0','length':length,'partition':next(iter(scope),None)}
        saved=context.replay_state
        if not context.rows:
            return {'value':[]}
        identity=hashlib.sha256(json.dumps(identity_payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        state=(PineAtrState.restore(deepcopy(saved['snapshot']),identity=identity,expected_length=length)
               if saved and 'snapshot' in saved else PineAtrState(length=length,identity=identity))
        if saved and set(saved) != {'snapshot'}:
            raise ValueError('pine_atr checkpoint shape invalid')
        values=[]
        numeric={key:numeric_series(inputs[key]) for key in ('high','low','close')}
        for i,row in enumerate(context.rows):
            if not isinstance(row,Mapping):raise ValueError('pine_atr anchor must be an object')
            if any(row[k] is not True for k in ('closed','confirmed','is_closed','isClosed') if k in row):
                raise ValueError('pine_atr requires closed bars')
            # Input timestamp must be the anchor timestamp, never a fabricated clock.
            from ati_shared_sdk.common.strategy_semantics.feature_frame import parse_utc_timestamp
            if parse_utc_timestamp(inputs['timestamp'][i],path='pine_atr.timestamp') != parse_utc_timestamp(row.get('timestamp'),path='pine_atr.anchor'):
                raise ValueError('pine_atr clock must match anchor')
            values.append(state.update(inputs['timestamp'][i],numeric['high'][i],numeric['low'][i],numeric['close'][i]))
        # Commit only after the entire chunk validates; invalid late rows are atomic.
        if saved is not None:
            saved.clear();saved['snapshot']=state.snapshot()
        return {'value':values}


KERNEL=PineAtrKernel()
