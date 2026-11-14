"""Closed-bar ordered extrema event producers, independent of pool ownership.

Period identity is supplied by the caller's authoritative calendar, never derived
from a guessed exchange timezone. Sessions use the canonical bar opening instant.
"""
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import hashlib
import json
import re
from .liquidity_pool_reducer import _number, _integer
from ..workflow_timeframes import require_fixed_bar_timeframe_seconds

SESSION_CONFIG_SPEC = {
 'timezone': {'type':'string','default':'UTC'},
 'sessions': {'type':'array','default':[]},
 'emitEvents': {'type':'boolean','default':True},
 'maxTimeframeSeconds': {'type':'integer','default':3600,'minimum':1,'maximum':86400},
 'sourceClass': {'type':'integer','default':2,'minimum':0,'maximum':1000000},
}
PERIOD_CONFIG_SPEC = {
 'periodColumn': {'type':'string','default':'periodIdentity'},
 'highKind': {'type':'string','default':'PH'}, 'lowKind': {'type':'string','default':'PL'},
 'emitEvents': {'type':'boolean','default':True},
 'sourceClass': {'type':'integer','default':3,'minimum':0,'maximum':1000000},
}
SESSION_OUTPUTS=('sessionValue','anySessOn','anyIn','in2or3or4','levelEvents')
PERIOD_OUTPUTS=('levelEvents',)


def _stamp(value):
    if isinstance(value, datetime):
        stamp=value
    elif isinstance(value,str):
        stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
    else: raise ValueError('timestamp must be offset-aware ISO time')
    if stamp.tzinfo is None or stamp.utcoffset() is None:raise ValueError('timestamp must have timezone')
    return stamp.astimezone(timezone.utc)


def _config(config,spec):
    if not isinstance(config,Mapping) or set(config)-set(spec):raise ValueError('unknown extrema configuration')
    result={k:deepcopy(v['default']) for k,v in spec.items()}; result.update(deepcopy(dict(config)))
    for k,rule in spec.items():
        value=result[k];type_=rule['type']
        if type_=='boolean' and type(value) is not bool:raise ValueError(f'{k} must be boolean')
        if type_=='integer':_integer(value,k,rule['minimum'],rule['maximum'])
        if type_=='string' and (not isinstance(value,str) or not value.strip()):raise ValueError(f'{k} must be nonempty')
        if k in ('highKind','lowKind') and len(value)>128:raise ValueError('event kind too long')
        if type_=='array' and not isinstance(value,list):raise ValueError(f'{k} must be list')
    return result


def _checkpoint(kind,config,checkpoint):
    digest=hashlib.sha256(json.dumps(config,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    if checkpoint is None:return {'kind':kind,'configHash':digest,'partitions':{}}
    if (not isinstance(checkpoint,Mapping) or set(checkpoint)!={'kind','configHash','partitions'}
        or checkpoint['kind']!=kind or checkpoint['configHash']!=digest or not isinstance(checkpoint['partitions'],Mapping)):
        raise ValueError('extrema checkpoint configuration mismatch')
    return deepcopy(dict(checkpoint))


def _bar(row,partitions):
    if not isinstance(row,Mapping):raise ValueError('row must be mapping')
    if any(k in row and row[k] is not True for k in ('closed','confirmed','is_closed','isClosed')):
        raise ValueError('extrema requires closed bars')
    identity=[row.get('symbol'),row.get('timeframe')]
    if any(not isinstance(x,str) or not x for x in identity):raise ValueError('partition required')
    key=json.dumps(identity,separators=(',',':'))
    stamp=_stamp(row.get('timestamp')); old=partitions.get(key)
    if old is not None:
        if not isinstance(old,Mapping) or set(old)!={'timestamp','index','data'}:raise ValueError('invalid extrema checkpoint partition')
        _integer(old['index'],'checkpoint index',0,2**53-2)
        if stamp<=_stamp(old['timestamp']):raise ValueError('duplicate or out-of-order bar')
        index=old['index']+1
    else:index=0
    if 'barIndex' in row and (type(row['barIndex']) is not int or row['barIndex']!=index):raise ValueError('barIndex mismatch')
    high,low=_number(row.get('high'),'high'),_number(row.get('low'),'low')
    if high<low:raise ValueError('invalid OHLC bounds')
    events=deepcopy(row.get('levelEvents',[]))
    if not isinstance(events,list):raise ValueError('levelEvents must be list')
    for event in events:
        if not isinstance(event,Mapping) or set(event)!={'level','originBarIndex','side','sourceClass','kind'}:raise ValueError('invalid event shape')
        if event['level'] is not None:event['level']=_number(event['level'],'event.level')
        _integer(event['originBarIndex'],'origin',0,index)
        if type(event['side']) is not int or event['side'] not in (-1,1):raise ValueError('invalid event side')
        _integer(event['sourceClass'],'source',0,1000000)
        if not isinstance(event['kind'],str) or len(event['kind'])>128:raise ValueError('invalid event kind')
    return key,stamp,index,high,low,events,deepcopy(old['data']) if old else None


def _extrema(high,low,index):return {'hi':high,'lo':low,'hiB':index,'loB':index}

def _check_extrema(data,index):
    if not isinstance(data,Mapping) or set(data)!={'hi','lo','hiB','loB'}:raise ValueError('invalid extrema state')
    hi,lo=_number(data['hi'],'state hi'),_number(data['lo'],'state lo')
    if hi<lo:raise ValueError('invalid extrema state range')
    _integer(data['hiB'],'hiB',0,index);_integer(data['loB'],'loB',0,index)
    return {'hi':hi,'lo':lo,'hiB':data['hiB'],'loB':data['loB']}


def _update(data,high,low,index):
    if high>data['hi']:data.update(hi=high,hiB=index)
    if low<data['lo']:data.update(lo=low,loB=index)


def _emit(events,data,source,high_kind,low_kind):
    events.extend([{'level':data['hi'],'originBarIndex':data['hiB'],'side':1,'sourceClass':source,'kind':high_kind},
                   {'level':data['lo'],'originBarIndex':data['loB'],'side':-1,'sourceClass':source,'kind':low_kind}])


def _minutes(text):
    if not isinstance(text,str) or not re.fullmatch(r'\d{2}:\d{2}',text):raise ValueError('session boundary must be HH:MM')
    hour,minute=map(int,text.split(':'))
    if hour>23 or minute>59:raise ValueError('invalid session boundary')
    return 60*hour+minute


def scan_session_extrema(rows,config,checkpoint=None):
    config=_config(config,SESSION_CONFIG_SPEC);zone=ZoneInfo(config['timezone']); sessions=config['sessions']
    if len(sessions)>16:raise ValueError('too many sessions')
    boundaries=[]; names=set()
    for item in sessions:
        if not isinstance(item,Mapping) or set(item)!={'name','start','end','enabled'}:raise ValueError('invalid session config')
        if not isinstance(item['name'],str) or not item['name'] or len(item['name'])>126 or item['name'] in names or type(item['enabled']) is not bool:raise ValueError('invalid session name/enabled')
        names.add(item['name']);boundaries.append((_minutes(item['start']),_minutes(item['end'])))
    cp=_checkpoint('session_extrema.v1',config,checkpoint); result=[]
    for row in rows:
        key,stamp,index,high,low,events,data=_bar(row,cp['partitions'])
        # Standard historical/live market bars are opening-timestamped; explicit
        # start/end remains authoritative for frames carrying another timestamp clock.
        # Resolve only the local session clock, never rewrite row timestamps/OHLC.
        start=_stamp(row['start']) if row.get('start') is not None else stamp
        end=(_stamp(row['end']) if row.get('end') is not None else
             start+timedelta(seconds=require_fixed_bar_timeframe_seconds(row.get('timeframe'))))
        if end<=start:raise ValueError('invalid bar interval')
        seconds=(end-start).total_seconds();allowed=seconds<86400 and seconds<=config['maxTimeframeSeconds']
        local=start.astimezone(zone);minute=60*local.hour+local.minute
        inside=[bool(s['enabled'] and allowed and (a<=minute<b if a<b else minute>=a or minute<b if a>b else True)) for s,(a,b) in zip(sessions,boundaries)]
        if data is None:data=[{'active':False,'extrema':None} for _ in sessions]
        if not isinstance(data,list) or len(data)!=len(sessions):raise ValueError('invalid session checkpoint')
        for offset,(session,now) in enumerate(zip(sessions,inside)):
            old=data[offset]
            if not isinstance(old,Mapping) or set(old)!={'active','extrema'} or type(old['active']) is not bool:raise ValueError('invalid session checkpoint state')
            if old['extrema'] is not None:old['extrema']=_check_extrema(old['extrema'],index-1)
            if old['active'] and old['extrema'] is None:raise ValueError('missing active session extrema')
            if now:
                if not old['active']:old.update(active=True,extrema=_extrema(high,low,index))
                else:_update(old['extrema'],high,low,index)
            elif old['active']:
                old['active']=False
                if config['emitEvents']:_emit(events,old['extrema'],config['sourceClass'],session['name']+' H',session['name']+' L')
        value={'anySessOn':bool(allowed and any(s['enabled'] for s in sessions)), 'anyIn':any(inside),'in2or3or4':any(inside[1:4]),'inside':inside}
        cp['partitions'][key]={'timestamp':stamp.isoformat(),'index':index,'data':data}
        result.append({**row,'barIndex':index,'levelEvents':events,'sessionValue':value,**{k:value[k] for k in ('anySessOn','anyIn','in2or3or4')}})
    return result,cp


def scan_period_extrema(rows,config,checkpoint=None):
    config=_config(config,PERIOD_CONFIG_SPEC);cp=_checkpoint('period_extrema.v1',config,checkpoint);result=[]
    for row in rows:
        key,stamp,index,high,low,events,data=_bar(row,cp['partitions'])
        identity=row.get(config['periodColumn'])
        if isinstance(identity,bool) or not isinstance(identity,(str,int)) or identity=='':raise ValueError('authoritative period identity required')
        if data is not None:
            if not isinstance(data,Mapping) or set(data)!={'identity','extrema'}:raise ValueError('invalid period state')
            if isinstance(data['identity'],bool) or not isinstance(data['identity'],(str,int)) or data['identity']=='':raise ValueError('invalid restored period identity')
            data['extrema']=_check_extrema(data['extrema'],index-1)
        if data is None or identity!=data['identity']:
            if data is not None and config['emitEvents']:_emit(events,data['extrema'],config['sourceClass'],config['highKind'],config['lowKind'])
            data={'identity':identity,'extrema':_extrema(high,low,index)}
        else:_update(data['extrema'],high,low,index)
        cp['partitions'][key]={'timestamp':stamp.isoformat(),'index':index,'data':data}
        result.append({**row,'barIndex':index,'levelEvents':events})
    return result,cp
