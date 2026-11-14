"""Visual price-touch diagnostics only. Never executions, fills or exit intents."""
from copy import deepcopy
from .lifecycle_scan import scan,configuration,field,number
VERSION='1.0.0'
CONFIG_SPEC={'buyField':{'type':'field','default':'tradeBuy'},'sellField':{'type':'field','default':'tradeSell'},'evidenceField':{'type':'field','default':'signalEvidence'},'atrField':{'type':'field','default':'atr'},'enabled':{'type':'boolean','default':True},'stopBufferAtr':{'type':'number','default':0.25,'min':0,'max':1000000},'minimumRiskAtr':{'type':'number','default':0.25,'min':0,'max':1000000},'targetSpacingR':{'type':'number','default':1.,'min':0.000001,'max':1000000},'targetCount':{'type':'integer','default':3,'min':1,'max':100}}
OUTPUTS=('targetTouched','stopTouched','hypotheticalTargetState')
def initialize(p):return {'live':False,'direction':0,'stop':None,'targets':[],'hits':[]}
def step(state,row,index,p):
 s=deepcopy(state);target=stop=False;h,l,c=[number(row[k]) for k in ('high','low','close')]
 if p['enabled'] and s['live']:
  all_hit=True
  for k,lv in enumerate(s['targets']):
   if not s['hits'][k]:
    if lv is not None and (h>=lv if s['direction']>0 else l<=lv):s['hits'][k]=True;target=True
    else:all_hit=False
  if not all_hit and s['stop'] is not None and (l<=s['stop'] if s['direction']>0 else h>=s['stop']):stop=True;all_hit=True
  if all_hit:s['live']=False
 buy=row[p['buyField']];sell=row[p['sellField']]
 if type(buy)is not bool or type(sell)is not bool or buy and sell:raise ValueError('exclusive signal flags required')
 if p['enabled'] and (buy or sell):
  e=row[p['evidenceField']]
  if not isinstance(e,dict) or e.get('schemaVersion')!='arbitratedSignal.v1' or not isinstance(e.get('accepted'),dict):raise ValueError('accepted signal evidence required')
  d=1 if buy else -1;ext=number(e['accepted']['extreme']);atr=field(row,p,'atrField',nullable=True)
  risk=None if atr is None else max(abs(c-(ext-d*p['stopBufferAtr']*atr)),atr*p['minimumRiskAtr'])
  s={'live':True,'direction':d,'stop':None if risk is None else c-d*risk,'targets':[None if risk is None else c+d*k*p['targetSpacingR']*risk for k in range(1,p['targetCount']+1)],'hits':[False]*p['targetCount']}
 return s,{'targetTouched':target,'stopTouched':stop,'hypotheticalTargetState':{'schemaVersion':'hypotheticalTargetState.v1',**deepcopy(s),'isFillEvidence':False}}
def scan_hypothetical_targets(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='hypothetical_targets@'+VERSION,initialize=initialize,step=step,checkpoint=checkpoint)
