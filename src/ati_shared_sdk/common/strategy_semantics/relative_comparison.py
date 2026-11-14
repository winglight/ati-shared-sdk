"""Typed price/reference direction; null/equality behavior is explicit."""
import math
from .lifecycle_scan import scan,number
VERSION='1.0.0'
CONFIG_SPEC={
 'valueField':{'type':'field','default':'close'},
 'referenceField':{'type':'field','default':'referenceValue'},
 'nullPolicy':{'type':'enum','default':'null','values':['null','negative','zero','positive','error']},
 'equalPolicy':{'type':'enum','default':'zero','values':['null','negative','zero','positive','error']},
}
OUTPUTS=('relativeDirection',)
def configuration(raw):
 if not isinstance(raw,dict) or set(raw)-set(CONFIG_SPEC):raise ValueError('unknown comparison parameter')
 p={k:raw.get(k,v['default']) for k,v in CONFIG_SPEC.items()}
 for k,r in CONFIG_SPEC.items():
  if not isinstance(p[k],str) or not p[k] or p[k]!=p[k].strip():raise ValueError('invalid string binding/policy')
  if r['type']=='enum' and p[k] not in r['values']:raise ValueError('invalid comparison policy')
 return p

def step(state,row,index,p):
 for key in ('valueField','referenceField'):
  if p[key] not in row:raise ValueError('bound comparison field missing')
 a,b=row[p['valueField']],row[p['referenceField']]
 a=number(a,nullable=True);b=number(b,nullable=True)
 policy=p['nullPolicy'] if a is None or b is None else p['equalPolicy'] if a==b else None
 if policy=='error':raise ValueError('comparison policy rejected input')
 direction={'null':None,'negative':-1,'zero':0,'positive':1}[policy] if policy else (1 if a>b else -1)
 return state,{'relativeDirection':direction}

def scan_relative_comparison(rows,config,checkpoint=None):
 p=configuration(config)
 return scan(rows,p,name='relative_comparison@'+VERSION,initialize=lambda c:None,step=step,checkpoint=checkpoint)
