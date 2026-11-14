"""Versioned pure reducers executed under the existing Feature State Machine.

Reducers do not own clocks, partitions, external effects or persistence. This
state-machine branch owns restoration and commits only a complete scan result.
"""
from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping

VERSION = 'feature_state_machine.registered.v1'
CHECKPOINT_VERSION = 'state_checkpoint.registered.v1'
PROGRAM_REF = {'name': 'liquidity_level_lifecycle', 'version': '1.0.0'}
OUTPUTS = ('liquidityValue','liquidityLevels','liquidityUpSource','liquidityDownSource',
           'liquidityReversalUpSource','liquidityReversalDownSource',
           'liquidityRawBuySideSweep','liquidityRawSellSideSweep')
RESERVED = frozenset({'symbol','timestamp','timeframe','open','high','low','close','volume',
                     'start','end','barIndex','is_closed','isClosed','closed','confirmed','eventTime','availableAt'})

@dataclass(frozen=True)
class RegisteredStateProgram:
    reference: Mapping[str,str]
    parameters: Mapping[str,Any]
    outputs: Mapping[str,str]


def _parameters(value):
    from .liquidity_pool_reducer import compile_liquidity_level_config
    if not isinstance(value, Mapping) or 'version' in value:
        raise ValueError('parameters must be an object; version belongs in programRef')
    return compile_liquidity_level_config({'version':'liquidity_level_lifecycle.v1', **value})


def compile_registered_program(config, *, available_features=None):
    from .state_machine import CompiledStateMachineProgram, StateMachineError
    from .window_dsl import compile_window_program
    try:
        if (not isinstance(config, Mapping) or set(config)-{'version','programRef','parameters','outputs'}
                or not {'version','programRef','parameters'} <= set(config)):
            raise ValueError('registered programs require exact fields and cannot contain DSL')
        if config['version'] != VERSION or config['programRef'] != PROGRAM_REF:
            raise ValueError('unknown exact registered program version')
        params = _parameters(config['parameters'])
        aliases = config.get('outputs', {})
        if not isinstance(aliases, Mapping) or set(aliases)-set(OUTPUTS):
            raise ValueError('unknown registered output')
        outputs = {name: aliases.get(name,name) for name in OUTPUTS}
        if any(not isinstance(v,str) or not v.isascii() or not v.isidentifier() or v in RESERVED or
               (v in OUTPUTS and v != k) for k,v in outputs.items()):
            raise ValueError('output alias collides with a reserved field')
        if len(set(outputs.values())) != len(outputs):
            raise ValueError('output aliases must be unique')
        if available_features is not None:
            if not {params['eventsField'],params['atrField']} <= set(available_features):
                raise ValueError('registered program input fields missing')
            if set(outputs.values()) & set(available_features):
                raise ValueError('registered program cannot overwrite upstream fields')
        materialized = {'version':VERSION,'programRef':dict(PROGRAM_REF),
                        'parameters':{k:v for k,v in params.items() if k!='version'},'outputs':outputs}
        digest=hashlib.sha256(json.dumps(materialized,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
        return CompiledStateMachineProgram(config=materialized,config_hash=digest,
            partition_by=('symbol','timeframe'),windows=compile_window_program({}),machines=(),
            exports={},required_lookback=0,requires_unbounded_history=False,
            registered_program=RegisteredStateProgram(dict(PROGRAM_REF),params,outputs))
    except (TypeError,ValueError) as exc:
        raise StateMachineError(str(exc),code='state_machine_registered_program_invalid',path='config') from exc


def validate_registered_checkpoints(compiled, checkpoints):
    from .feature_frame import parse_utc_timestamp, utc_iso
    from .liquidity_pool_reducer import validate_liquidity_state
    if checkpoints is None: return {}
    if not isinstance(checkpoints, Mapping): raise ValueError('checkpoints must be a partition map')
    for key, cp in checkpoints.items():
        if (not isinstance(key,str) or not isinstance(cp,Mapping) or
            set(cp)!={'schemaVersion','configHash','programRef','partition','lastInputTimestamp','lastInputBarIndex','componentState'} or
            cp['schemaVersion']!=CHECKPOINT_VERSION or cp['configHash']!=compiled.config_hash or
            cp['programRef']!=compiled.registered_program.reference or
            not isinstance(cp['partition'],list) or len(cp['partition'])!=2 or
            any(not isinstance(v,str) or not v or '|' in v for v in cp['partition']) or
            '|'.join(cp['partition'])!=key or type(cp['lastInputBarIndex']) is not int or
            not 0<=cp['lastInputBarIndex']<2**53-1):
            raise ValueError('registered checkpoint identity mismatch')
        stamp=parse_utc_timestamp(cp['lastInputTimestamp'],path='checkpoint.lastInputTimestamp')
        if utc_iso(stamp)!=cp['lastInputTimestamp']:raise ValueError('checkpoint timestamp must be canonical')
        validate_liquidity_state(cp['componentState'],compiled.registered_program.parameters,cp['lastInputBarIndex'])
    return checkpoints


def registered_incremental_input(rows, config, checkpoints):
    """Retain source history for upstream computations; advance this owner once."""
    from .feature_frame import normalize_feature_frame, parse_utc_timestamp
    compiled=compile_registered_program(config)
    validated=validate_registered_checkpoints(compiled,checkpoints)
    if any(any(k in r and r[k] is not True for k in ('closed','confirmed','is_closed','isClosed')) for r in rows):
        raise ValueError('registered state programs require closed rows')
    normalized=normalize_feature_frame(rows,partition_by=compiled.partition_by)
    fresh=[]
    for row in normalized:
        key='|'.join(str(row[k]) for k in compiled.partition_by)
        cp=validated.get(key)
        if cp is None or parse_utc_timestamp(row['timestamp'],path='timestamp')>parse_utc_timestamp(cp['lastInputTimestamp'],path='checkpoint'):
            fresh.append(row)
    return fresh, compiled


def scan_registered_program(rows,compiled,*,checkpoints=None):
    from .feature_frame import normalize_feature_frame,parse_utc_timestamp,utc_iso
    from .state_machine import StateMachineError,StateMachineScanResult
    from .liquidity_pool_reducer import initialize_liquidity_state,step_liquidity_state
    program=compiled.registered_program
    try:
        if any(any(k in row and row[k] is not True for k in ('closed','confirmed','is_closed','isClosed')) for row in rows):
            raise ValueError('registered state programs require closed rows')
        normalized=normalize_feature_frame(rows,partition_by=compiled.partition_by)
        if checkpoints is not None and not isinstance(checkpoints,Mapping):
            raise ValueError('checkpoints must be a partition map')
        staged=deepcopy(dict(validate_registered_checkpoints(compiled, checkpoints))); output=[]
        for row in normalized:
            partition=[row[k] for k in compiled.partition_by]
            if any(not isinstance(x,str) or not x or '|' in x for x in partition):
                raise ValueError('invalid state-machine partition')
            key='|'.join(partition); cp=staged.get(key)
            if cp is not None:
                if (not isinstance(cp,Mapping) or set(cp)!={'schemaVersion','configHash','programRef','partition',
                    'lastInputTimestamp','lastInputBarIndex','componentState'} or
                    cp['schemaVersion']!=CHECKPOINT_VERSION or cp['configHash']!=compiled.config_hash or
                    cp['programRef']!=program.reference or cp['partition']!=partition or
                    type(cp['lastInputBarIndex']) is not int or not 0<=cp['lastInputBarIndex']<2**53-1):
                    raise ValueError('registered checkpoint identity mismatch')
                last=parse_utc_timestamp(cp['lastInputTimestamp'],path='checkpoint.lastInputTimestamp')
                if utc_iso(last)!=cp['lastInputTimestamp'] or parse_utc_timestamp(row['timestamp'],path='timestamp')<=last:
                    raise ValueError('duplicate or out-of-order registered bar')
                index=cp['lastInputBarIndex']+1; prior=cp['componentState']
            else:
                index,prior=0,initialize_liquidity_state()
            if 'barIndex' in row and (type(row['barIndex']) is not int or row['barIndex']!=index):
                raise ValueError('registered bar ordinal must match state-machine cursor')
            if set(program.outputs.values()) & row.keys():
                raise ValueError('registered output would overwrite upstream feature')
            state,values=step_liquidity_state(prior,row,program.parameters,index)
            if set(values)!=set(OUTPUTS): raise ValueError('registered output contract mismatch')
            output.append({**row,'barIndex':index,**{alias:deepcopy(values[name]) for name,alias in program.outputs.items()}})
            staged[key]={'schemaVersion':CHECKPOINT_VERSION,'configHash':compiled.config_hash,
                'programRef':dict(program.reference),'partition':partition,'lastInputTimestamp':row['timestamp'],
                'lastInputBarIndex':index,'componentState':state}
        return StateMachineScanResult(output,staged,[],0)
    except (TypeError,ValueError,KeyError) as exc:
        raise StateMachineError(str(exc),code='state_machine_replay_required',path='registeredProgram') from exc


def registered_program_contract():
    """One executable descriptor shared by the schema, catalog and guides."""
    defaults={k:v for k,v in _parameters({}).items() if k!='version'}
    def typed(v):
        if isinstance(v,bool):return {'type':'boolean'}
        if isinstance(v,int):return {'type':'integer'}
        if isinstance(v,float):return {'type':'number'}
        if isinstance(v,str):return {'type':'string','minLength':1}
        if isinstance(v,list):return {'type':'array','items':{'type':'integer','minimum':0,'maximum':1000000},'maxItems':64,'uniqueItems':True}
        return {'type':'object','additionalProperties':False,'required':['1','-1'],
            'properties':{k:{'type':'string','maxLength':128} for k in ('1','-1')}}
    props={k:{**typed(v),'default':deepcopy(v)} for k,v in defaults.items()}
    for k,lo,hi in [('capacityPerSide',1,1000),('maxAgeBars',0,1000000),('maxEventsPerBar',1,1024)]:props[k].update(minimum=lo,maximum=hi)
    for k in ('equalityAtrMultiplier','minimumSweepDepthAtr','mergeIncomingSource','mergePromotedSource'):props[k]['minimum']=0
    for k in ('mergeIncomingSource','mergePromotedSource'):props[k]['maximum']=1000000
    props['sourcePriority']['minItems']=1
    schema={'type':'object','additionalProperties':False,'required':['version','programRef','parameters'],
        'properties':{'version':{'const':VERSION},'programRef':{'const':dict(PROGRAM_REF)},
            'parameters':{'type':'object','additionalProperties':False,'properties':props},
            'outputs':{'type':'object','additionalProperties':False,
                'properties':{k:{'type':'string','pattern':'^[A-Za-z_][A-Za-z0-9_]*$'} for k in OUTPUTS}}}}
    return {'programRef':dict(PROGRAM_REF),'configSchema':schema,'parameters':defaults,
            'outputs':list(OUTPUTS),'requiresFixedOrigin':True,'checkpointSchema':CHECKPOINT_VERSION}


def registered_output_names(config):
    return set(compile_registered_program(config).registered_program.outputs.values()) if config.get('version')==VERSION else set()
