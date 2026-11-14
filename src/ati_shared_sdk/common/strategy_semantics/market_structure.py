"""Single-use confirmed-pivot close breaks, ordered high break then low break."""
from copy import deepcopy
from .lifecycle_scan import scan,configuration,field,number
VERSION='1.0.0'
CONFIG_SPEC={'highPivotField':{'type':'field','default':'structurePivotHigh'},'lowPivotField':{'type':'field','default':'structurePivotLow'}}
OUTPUTS=('structureDirection','structureBrokeUp','structureBrokeDown','structureChoch','structureBos','structureHigh','structureLow')
def initialize(p):return {'high':None,'low':None,'highUsed':True,'lowUsed':True,'direction':0}
def step(state,row,index,p):
 s=deepcopy(state);ph=field(row,p,'highPivotField',nullable=True);pl=field(row,p,'lowPivotField',nullable=True);c=number(row['close'])
 if ph is not None:s['high']=ph;s['highUsed']=False
 if pl is not None:s['low']=pl;s['lowUsed']=False
 up=down=choch=bos=False
 if not s['highUsed'] and c>s['high']:
  choch=s['direction']==-1;bos=not choch;up=True;s['direction']=1;s['highUsed']=True
 if not s['lowUsed'] and c<s['low']:
  choch=s['direction']==1;bos=not choch;down=True;s['direction']=-1;s['lowUsed']=True
 return s,dict(zip(OUTPUTS,(s['direction'],up,down,choch,bos,s['high'],s['low'])))
def scan_market_structure(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='market_structure@'+VERSION,initialize=initialize,step=step,checkpoint=checkpoint)
