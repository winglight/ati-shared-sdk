"""Atomic closed-bar scans shared by registered pure feature kernels.

This helper is not an external persistence owner. It returns a versioned state
value to the existing computation runtime; callers commit only successful work.
"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math

VERSION = 'causal_lifecycle_scan.v1'
def number(value, *, nullable=False):
    if value is None and nullable: return None
    if isinstance(value,bool) or not isinstance(value,(int,float,str,Decimal)): raise ValueError('finite numeric input required')
    try: result=float(value)
    except (ValueError,TypeError,OverflowError): raise ValueError('finite numeric input required') from None
    if not math.isfinite(result): raise ValueError('finite numeric input required')
    return result

def field(row,p,key,*,nullable=False):
    if p[key] not in row: raise ValueError('bound feature missing: '+p[key])
    return number(row[p[key]],nullable=nullable)

def configuration(raw,spec):
    if not isinstance(raw,dict) or set(raw)-set(spec): raise ValueError('unknown kernel parameter')
    out={k:deepcopy(raw.get(k,r['default'])) for k,r in spec.items()}
    for k,r in spec.items():
        v=out[k]; kind=r['type']
        if kind in ('field','enum'):
            if not isinstance(v,str) or not v or v!=v.strip():raise ValueError('invalid field/enum parameter')
            if kind=='enum' and v not in r['values']:raise ValueError('invalid enum parameter')
        elif kind=='boolean':
            if type(v) is not bool:raise ValueError('boolean parameter required')
        elif kind=='integer':
            if type(v) is not int:raise ValueError('integer parameter required')
        elif kind=='number':
            if isinstance(v,bool) or not isinstance(v,(int,float)):raise ValueError('numeric parameter required')
            out[k]=number(v)
        else:raise ValueError('unregistered parameter type')
        if 'min' in r and v<r['min'] or 'max' in r and v>r['max']:raise ValueError('parameter out of range')
    return out

def _stamp(value):
    if not isinstance(value,str):raise ValueError('timestamp required')
    t=datetime.fromisoformat(value.replace('Z','+00:00'))
    if t.tzinfo is None:raise ValueError('timezone required')
    return t.astimezone(timezone.utc)

def scan(rows, config, *, name, initialize, step, checkpoint=None):
    identity=hashlib.sha256(json.dumps([name,config],sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    if checkpoint is not None:
        if (not isinstance(checkpoint,dict) or set(checkpoint)!={'version','configHash','partitions'} or checkpoint['version']!=VERSION or checkpoint['configHash']!=identity or not isinstance(checkpoint['partitions'],dict)):
            raise ValueError('checkpoint version/config mismatch')
        for key,p in checkpoint['partitions'].items():
            if not isinstance(key,str) or not isinstance(p,dict) or set(p)!={'timestamp','barIndex','state'} or type(p['barIndex']) is not int or not 0<=p['barIndex']<2**53-1:raise ValueError('invalid checkpoint partition')
            ids=json.loads(key)
            if not isinstance(ids,list) or len(ids)!=2 or any(not isinstance(x,str) or not x for x in ids) or json.dumps(ids,separators=(',',':'))!=key:raise ValueError('invalid checkpoint key')
            _stamp(p['timestamp'])
        json.dumps(checkpoint,allow_nan=False)
    state=deepcopy(checkpoint) if checkpoint is not None else {'version':VERSION,'configHash':identity,'partitions':{}}
    result=[]
    for source in rows:
        row=deepcopy(dict(source))
        flags=[row[k] for k in ('closed','confirmed','is_closed','isClosed') if k in row]
        if not flags or any(x is not True for x in flags):raise ValueError('closed bar required')
        ids=[row.get('symbol'),row.get('timeframe')]
        if any(not isinstance(x,str) or not x for x in ids):raise ValueError('partition identity required')
        key=json.dumps(ids,separators=(',',':'));stamp=_stamp(row.get('timestamp'))
        o,h,l,c=[number(row.get(k)) for k in ('open','high','low','close')]
        if not l<=min(o,c)<=max(o,c)<=h:raise ValueError('inconsistent OHLC')
        old=state['partitions'].get(key); index=old['barIndex']+1 if old else 0
        if old and stamp<=_stamp(old['timestamp']):raise ValueError('duplicate/out-of-order bar')
        if 'barIndex' in row and (type(row['barIndex']) is not int or row['barIndex']!=index):raise ValueError('barIndex gap')
        current=old['state'] if old else initialize(config)
        new,outputs=step(current,row,index,config)
        if set(outputs)&set(row):raise ValueError('output collision')
        result.append({**row,**deepcopy(outputs)})
        state['partitions'][key]={'timestamp':stamp.isoformat(),'barIndex':index,'state':new}
    json.dumps(state,allow_nan=False)
    return result,state
