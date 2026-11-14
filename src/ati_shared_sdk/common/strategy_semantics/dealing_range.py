"""Pivot anchored extrema stretched on subsequent bars, or bounded lookback."""
from copy import deepcopy
from .lifecycle_scan import scan,configuration,field,number
VERSION='1.0.0'
CONFIG_SPEC={'highPivotField':{'type':'field','default':'structurePivotHigh'},'lowPivotField':{'type':'field','default':'structurePivotLow'},'mode':{'type':'enum','default':'structure','values':['structure','lookback']},'lookbackBars':{'type':'integer','default':100,'min':1,'max':10000},'equilibriumBand':{'type':'number','default':0.1,'min':0,'max':0.5}}
OUTPUTS=('dealingHigh','dealingLow','dealingPosition','dealingZone')
def initialize(p):return {'hi':None,'lo':None,'highs':[],'lows':[]}
def step(state,row,index,p):
 s=deepcopy(state);ph=field(row,p,'highPivotField',nullable=True);pl=field(row,p,'lowPivotField',nullable=True);h,l,c=[number(row[k]) for k in ('high','low','close')]
 if ph is not None:s['hi']=ph
 elif s['hi'] is not None and h>s['hi']:s['hi']=h
 if pl is not None:s['lo']=pl
 elif s['lo'] is not None and l<s['lo']:s['lo']=l
 s['highs']=(s['highs']+[h])[-p['lookbackBars']:];s['lows']=(s['lows']+[l])[-p['lookbackBars']:]
 use=p['mode']=='lookback' or s['hi'] is None or s['lo'] is None
 hi=max(s['highs']) if use else s['hi'];lo=min(s['lows']) if use else s['lo']
 pos=max(0.,min(1.,(c-lo)/(hi-lo))) if hi>lo else 0.5
 zone=-1 if pos>0.5+p['equilibriumBand'] else 1 if pos<0.5-p['equilibriumBand'] else 0
 return s,dict(zip(OUTPUTS,(hi,lo,pos,zone)))
def scan_dealing_range(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='dealing_range@'+VERSION,initialize=initialize,step=step,checkpoint=checkpoint)
