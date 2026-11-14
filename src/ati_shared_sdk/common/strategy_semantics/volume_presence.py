"""Cumulative volume presence and threshold against the preceding average."""
from .lifecycle_scan import scan,configuration,field
VERSION='1.0.0'
CONFIG_SPEC={'volumeField':{'type':'field','default':'volume'},'averageField':{'type':'field','default':'volumeAverage'},'filterEnabled':{'type':'boolean','default':True},'multiplier':{'type':'number','default':1.2,'min':0,'max':1000000}}
OUTPUTS=('hasVolume','volumeEligible','volumeAboveThreshold')
def step(state,row,index,p):
 v=field(row,p,'volumeField',nullable=True);avg=field(row,p,'averageField',nullable=True)
 if v is not None and v<0 or avg is not None and avg<0:raise ValueError('volume cannot be negative')
 total=state['total']+(v or 0.);has=total>0
 above=v is not None and v>=(state['average'] or 0.)*p['multiplier']
 return {'total':total,'average':avg},{'hasVolume':has,'volumeEligible':not p['filterEnabled'] or not has or above,'volumeAboveThreshold':has and above}
def scan_volume_presence(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='volume_presence@'+VERSION,initialize=lambda p:{'total':0.,'average':None},step=step,checkpoint=checkpoint)
