"""Typed adapters for versioned pure algorithms on the existing computation node.

No workflow expressions, hidden bar fetch, or external persistence are introduced.
The computation owner supplies isolated, staged per-instance replay state.
"""
from copy import deepcopy
from importlib import import_module
from collections.abc import Mapping, Sequence
import hashlib
import json

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.feature_frame import parse_utc_timestamp
from .base import (IndicatorDefinition,IndicatorKernel,InputPortDefinition,OutputPortDefinition,
                   ParameterDefinition,validate_and_materialize_parameters)

_PREFIX='ati_shared_sdk.common.strategy_semantics.'
_BOOL=frozenset('structureBrokeUp structureBrokeDown structureBos structureChoch inducementBullTaken inducementBearTaken hasVolume volumeEligible volumeAboveThreshold tradeBuy tradeSell trendBuy trendSell reversalBuy reversalSell targetTouched stopTouched anySessionActive anySessOn anyIn in2or3or4 inducementBullEvent inducementBearEvent'.split())
_OBJECT={'periodGrouping':'observedPeriodGrouping.v1','sessionValue':'sessionActivity.v1','sessionActive':'sessionActivity.v1','confirmation':'sweepConfirmation.v1',
         'signalEvidence':'arbitratedSignal.v1','hypotheticalTargetState':'hypotheticalTargetState.v1'}

def _port(name):
    if name=='events':return OutputPortDefinition(name,'series<liquidityLevelEvents.v1>',nullable=False)
    if name in _BOOL:return OutputPortDefinition(name,'series<boolean>',nullable=False)
    if name in _OBJECT:return OutputPortDefinition(name,'series<'+_OBJECT[name]+'|null>',nullable=name!='sessionActive')
    return OutputPortDefinition(name)


def _parameters_from_spec(spec):
    parameters=[]
    for name, field in spec.items():
        kind=field['type']; kind={'field':'string','enum':'string'}.get(kind,kind)
        kwargs={'minimum':field.get('min',field.get('minimum')),'maximum':field.get('max',field.get('maximum')),
                'enum':tuple(field.get('values',field.get('enum',())))}
        if 'default' in field:kwargs['default']=deepcopy(field['default'])
        parameters.append(ParameterDefinition(name,kind,**kwargs))
    return parameters


class CausalComponentKernel(IndicatorKernel):
    def __init__(self,name,version,module,function,parameters,outputs,*,events=False):
        self._module=import_module(_PREFIX+module)
        self._scan=getattr(self._module,function)
        self._events=events
        self._outputs=tuple(outputs)
        self.definition=IndicatorDefinition(name=name,version=version,title=name.replace('_',' ').title(),
            title_zh=name,description=getattr(self._module,'DESCRIPTION','Versioned closed-bar algorithm with owner-managed ordered replay.'),
            description_zh=getattr(self._module,'DESCRIPTION_ZH','版本化闭合K线算法，增量状态由既有运行时管理。'),category='causal_state',
            input_ports=(InputPortDefinition('frame',data_type='barFrame',default_ref='source.frame'),),
            parameters=tuple(parameters),output_ports=tuple(_port(n) for n in outputs))

    def _parameters(self, supplied):
        return validate_and_materialize_parameters(self.definition,supplied,apply_defaults=True)

    def _pure(self,params):
        pure=deepcopy(params)
        if self._events:pure.pop('eventsField')
        return pure

    def validate_configuration(self,inputs,parameters):
        params=self._parameters(parameters)
        if self._events and (not isinstance(params['eventsField'],str) or params['eventsField']!=params['eventsField'].strip()):
            raise ValueError('eventsField must be a literal column binding')
        # The algorithm owns its exact typed parameter contract; empty input
        # performs executable configuration validation without fabricating bars.
        self._scan([],self._pure(params))

    def required_history(self,parameters):
        self.validate_configuration({},parameters)
        return HistoryRequirement.bars(0)

    def catalog_metadata(self):
        return {**({'groupingContract':deepcopy(self._module.GROUPING_CONTRACT)} if hasattr(self._module,'GROUPING_CONTRACT') else {}), 'statefulness':'partitioned_ordered_state','requiresFixedOrigin':True,
                'checkpointSchema':'registered-causal-kernel-state.v1',
                'supportedNodeTypes':['feature.computation_transform','feature.indicator_pack'],
                'preferredNodeType':'feature.computation_transform',
                'frameBindingsByNodeType':{'feature.computation_transform':'source.frame','feature.indicator_pack':'bar.frame'},
                'availability':{'batch':True,'streaming':True,'streamingMode':'closed_ordered_checkpoint_chunks',
                                'rowCardinality':'anchor','clock':'inherit'}}

    def compute(self,context,inputs,parameters):
        params=self._parameters(parameters)
        self.validate_configuration(inputs,params)
        frame=inputs.get('frame')
        if not isinstance(frame,Sequence) or isinstance(frame,(str,bytes)) or len(frame)!=len(context.rows):
            raise ValueError('registered frame must match anchor cardinality')
        prepared=[]
        for source,anchor in zip(frame,context.rows):
            if not isinstance(source,Mapping) or not isinstance(anchor,Mapping):raise ValueError('frame row must be an object')
            if any(source.get(k)!=anchor.get(k) for k in ('symbol','timeframe')):
                raise ValueError('registered frame partition must match anchor')
            if parse_utc_timestamp(source.get('timestamp'),path='frame.timestamp')!=parse_utc_timestamp(anchor.get('timestamp'),path='anchor.timestamp'):
                raise ValueError('registered frame timestamp must match anchor')
            if any(k in source and source[k] is not True for k in ('closed','confirmed','is_closed','isClosed')):
                raise ValueError('registered kernel requires closed bars')
            row=deepcopy(dict(source))
            # Absent closure flags inherit the source owner's closed-row admission;
            # an explicitly false flag is never replaced by this default.
            row.setdefault('is_closed',True)
            if self._events:
                field=params['eventsField']
                if field:
                    if field not in row or not isinstance(row[field],list):raise ValueError('bound events field missing or invalid')
                    row['levelEvents']=deepcopy(row[field])
                elif 'levelEvents' not in row:row['levelEvents']=[]
            prepared.append(row)
        identity=hashlib.sha256(json.dumps([self.definition.name,self.definition.version,params],sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
        saved=context.replay_state
        if saved:
            if (set(saved)!={'schemaVersion','identity','state'} or saved['schemaVersion']!='registered-causal-kernel-state.v1'
                    or saved['identity']!=identity):raise ValueError('registered kernel checkpoint identity mismatch')
            checkpoint=deepcopy(saved['state'])
        else:checkpoint=None
        rows,state=self._scan(prepared,self._pure(params),checkpoint)
        if len(rows)!=len(prepared):raise ValueError('registered output cardinality changed')
        output={}
        for name in self._outputs:
            source='levelEvents' if self._events and name=='events' else name
            if any(source not in row for row in rows):raise ValueError('registered declared output missing')
            output[name]=[deepcopy(row[source]) for row in rows]
        committed={'schemaVersion':'registered-causal-kernel-state.v1','identity':identity,'state':state}
        json.dumps(committed,allow_nan=False)
        if saved is not None:
            saved.clear();saved.update(committed)
        return output


def _component(name,module,*,version='1.0.0',prefix='',events=False,function=None):
    mod=import_module(_PREFIX+module)
    spec=getattr(mod,prefix+'CONFIG_SPEC')
    outputs=getattr(mod,prefix+'OUTPUTS')
    parameters=_parameters_from_spec(spec)
    if events:
        parameters.append(ParameterDefinition('eventsField','string',default=''))
        outputs=tuple('events' if n=='levelEvents' else n for n in outputs)
    return CausalComponentKernel(name,version,module,function or ('scan_'+module),parameters,outputs,events=events)

CAUSAL_COMPONENT_KERNELS=(
 _component('session_extrema','level_events',prefix='SESSION_',events=True,function='scan_session_extrema'),
 _component('period_extrema','level_events',prefix='PERIOD_',events=True,function='scan_period_extrema'),
 _component('period_extrema','observed_period_extrema',version='2.0.0',events=True),
 _component('pivot_high_low','confirmed_pivots',version='2.0.0',events=True),
 _component('structure_break','market_structure'),
 _component('post_break_inducement','inducement_state'),
 _component('range_zone','dealing_range'),
 _component('volume_availability','volume_presence'),
 _component('sweep_confirmation','pending_confirmation'),
 _component('priority_signal_arbitration','graded_signal_arbitration'),
 _component('hypothetical_targets','hypothetical_targets'),
 _component('relative_comparison','relative_comparison'),
)
CAUSAL_REPLAY_VERSIONS=frozenset((k.definition.name,k.definition.version) for k in CAUSAL_COMPONENT_KERNELS)
