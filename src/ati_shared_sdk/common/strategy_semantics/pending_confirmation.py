"""Ordered sweep confirmation with frozen sweep-time filters.

A new sweep replaces pending work before cancellation/confirmation; confirmation
cannot occur on the creation bar. This is a pure feature, not an order.
"""
from copy import deepcopy
from .lifecycle_scan import scan,configuration,field,number
VERSION='1.0.0'
CONFIG_SPEC={
 'poolField':{'type':'field','default':'liquidityValue'},
 'channel':{'type':'enum','default':'trend','values':['trend','reversal']},
 'mode':{'type':'enum','default':'close_back','values':['close_back','next_close','internal_break']},
 'windowBars':{'type':'integer','default':5,'min':1,'max':10000},
 'internalHighField':{'type':'field','default':'internalHigh'},'internalLowField':{'type':'field','default':'internalLow'},
 'sessionMode':{'type':'enum','default':'any','values':['any','inside','focus']},
 'anySessionEnabledField':{'type':'field','default':'anySessOn'},'inSessionField':{'type':'field','default':'anyIn'},'inFocusSessionField':{'type':'field','default':'in2or3or4'},
 'volumeEligibleField':{'type':'field','default':'volumeEligible'},'structureField':{'type':'field','default':'structureDirection'},'zoneField':{'type':'field','default':'dealingZone'},
 'againstStructure':{'type':'boolean','default':False},'requireZone':{'type':'boolean','default':False},
}
OUTPUTS=('confirmation',)
def _bool(row,name):
 if name not in row or type(row[name])is not bool:raise ValueError('boolean feature required: '+name)
 return row[name]
def initialize(p):return {'pending':None}
def step(state,row,index,p):
 s=deepcopy(state);pool=row[p['poolField']]
 if not isinstance(pool,dict):raise ValueError('pool evidence required')
 up,down=('up','down') if p['channel']=='trend' else ('revUp','revDown')
 if any(type(pool.get(k))is not int or pool[k]<-1 for k in (up,down)):raise ValueError('pool source mask invalid')
 direction=1 if pool[up]>=0 and pool[down]<0 else -1 if pool[down]>=0 and pool[up]<0 else 0
 fire=None;h,l,c=[number(row[k]) for k in ('high','low','close')]
 if direction:
  src=pool[up if direction>0 else down];level=pool.get((up if direction>0 else down)+'Level')
  if not isinstance(level,dict) or not isinstance(level.get('kind'),str):raise ValueError('chosen sweep level required')
  session=True
  if p['sessionMode']!='any':
   session=not _bool(row,p['anySessionEnabledField']) or _bool(row,p['inSessionField'] if p['sessionMode']=='inside' else p['inFocusSessionField'])
  structure=field(row,p,'structureField');zone=field(row,p,'zoneField')
  captured={'direction':direction,'source':src,'kind':level['kind'],'extreme':l if direction>0 else h,'sweepBar':index,
   'sessionOk':session,'volumeOk':_bool(row,p['volumeEligibleField']),
   'trendOk':not p['againstStructure'] or structure==-direction,
   'zoneOk':not p['requireZone'] or (zone>0 if direction>0 else zone<0)}
  if p['mode']=='close_back':fire=captured;s['pending']=None
  else:
   pivot=field(row,p,'internalHighField' if direction>0 else 'internalLowField',nullable=True)
   trigger=h if direction>0 else l
   if p['mode']=='internal_break' and pivot is not None and (pivot>c if direction>0 else pivot<c):trigger=pivot
   s['pending']={**captured,'trigger':trigger}
 elif s['pending'] is not None:
  pending=s['pending'];d=pending['direction']
  if index-pending['sweepBar']>p['windowBars'] or (l<pending['extreme'] if d>0 else h>pending['extreme']):s['pending']=None
  elif c>pending['trigger'] if d>0 else c<pending['trigger']:fire=deepcopy(pending);s['pending']=None
 if fire is not None:fire.pop('trigger',None)
 return s,{'confirmation':{'schemaVersion':'sweepConfirmation.v1','channel':p['channel'],'fired':fire,'pending':deepcopy(s['pending'])}}
def scan_pending_confirmation(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='pending_confirmation@'+VERSION,initialize=initialize,step=step,checkpoint=checkpoint)
