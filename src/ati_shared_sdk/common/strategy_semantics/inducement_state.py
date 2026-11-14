"""Arm on a structure break, then consume an internal pivot formed after it."""
from copy import deepcopy
from .lifecycle_scan import scan,configuration,field,number
VERSION='1.0.0'
CONFIG_SPEC={'highPivotField':{'type':'field','default':'internalPivotHigh'},'lowPivotField':{'type':'field','default':'internalPivotLow'},'breakUpField':{'type':'field','default':'structureBrokeUp'},'breakDownField':{'type':'field','default':'structureBrokeDown'},'pivotRightBars':{'type':'integer','default':3,'min':1,'max':10000}}
OUTPUTS=('internalHigh','internalLow','inducementDirection','inducementLevel','inducementBullBar','inducementBearBar','inducementBullEvent','inducementBearEvent')
def initialize(p):return {'hi':None,'lo':None,'direction':0,'arm':None,'level':None,'bull':None,'bear':None}
def step(state,row,index,p):
 s=deepcopy(state);ph=field(row,p,'highPivotField',nullable=True);pl=field(row,p,'lowPivotField',nullable=True)
 if ph is not None:s['hi']=ph
 if pl is not None:s['lo']=pl
 up=row[p['breakUpField']];down=row[p['breakDownField']]
 if type(up)is not bool or type(down)is not bool:raise ValueError('break event boolean required')
 if up or down:s.update(direction=1 if up and not down else -1 if down and not up else 0,arm=index,level=None)
 new=pl if s['direction']==1 else ph if s['direction']==-1 else None
 if new is not None and s['arm'] is not None and index-p['pivotRightBars']>s['arm']:s['level']=new
 bull=bear=False
 if s['direction'] and s['level'] is not None and (number(row['low'])<s['level'] if s['direction']>0 else number(row['high'])>s['level']):
  if s['direction']>0:bull=True;s['bull']=index
  else:bear=True;s['bear']=index
  s['direction']=0;s['level']=None
 return s,dict(zip(OUTPUTS,(s['hi'],s['lo'],s['direction'],s['level'],s['bull'],s['bear'],bull,bear)))
def scan_inducement_state(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='inducement_state@'+VERSION,initialize=initialize,step=step,checkpoint=checkpoint)
