"""Grade confirmed candidates, then arbitrate trend before reversal cooldown.

Display toggles gate emitted trade flags only, never the shared cooldown update.
"""
from .lifecycle_scan import scan,configuration,field,number
VERSION='1.0.0'
CONFIG_SPEC={
 'trendConfirmationField':{'type':'field','default':'trendConfirmation'},'reversalConfirmationField':{'type':'field','default':'reversalConfirmation'},
 'structureField':{'type':'field','default':'structureDirection'},'emaField':{'type':'field','default':'ema200'},'htfDirectionField':{'type':'field','default':'higherTimeframeDirection'},'atrField':{'type':'field','default':'atr'},
 'inducementBullBarField':{'type':'field','default':'inducementBullBar'},'inducementBearBarField':{'type':'field','default':'inducementBearBar'},'volumeAboveThresholdField':{'type':'field','default':'volumeAboveThreshold'},
 'trendMode':{'type':'enum','default':'structure','values':['structure','ema','off']},'requireInducement':{'type':'boolean','default':False},'inducementWindowBars':{'type':'integer','default':30,'min':1,'max':1000000},
 'minimumGrade':{'type':'integer','default':1,'min':0,'max':2},'cooldownBars':{'type':'integer','default':5,'min':0,'max':1000000},'displacementAtr':{'type':'number','default':1.,'min':0,'max':1000000},
 'showTrend':{'type':'boolean','default':True},'showReversal':{'type':'boolean','default':True},
}
OUTPUTS=('trendBuy','trendSell','reversalBuy','reversalSell','tradeBuy','tradeSell','signalEvidence')
def _fired(row,key,channel):
 item=row[key]
 if not isinstance(item,dict) or item.get('schemaVersion')!='sweepConfirmation.v1' or item.get('channel')!=channel:raise ValueError('confirmation contract mismatch')
 f=item.get('fired')
 if f is not None and (f.get('direction')not in(-1,1) or type(f.get('source'))is not int or f['source']<0 or any(type(f.get(k))is not bool for k in('sessionOk','volumeOk','trendOk','zoneOk'))):raise ValueError('invalid fired confirmation')
 return f

def step(state,row,index,p):
 t=_fired(row,p['trendConfirmationField'],'trend');r=_fired(row,p['reversalConfirmationField'],'reversal');last=state;tg=rg=0
 if t:
  d=t['direction'];close=number(row['close']);structure=field(row,p,'structureField');ema=field(row,p,'emaField',nullable=True)
  trend=structure==d if p['trendMode']=='structure' else (ema is not None and (close>ema if d>0 else close<ema)) if p['trendMode']=='ema' else True
  taken=field(row,p,'inducementBullBarField' if d>0 else 'inducementBearBarField',nullable=True)
  if taken is not None and (not taken.is_integer() or not 0<=taken<=index):raise ValueError('inducement bar invalid')
  recent=taken is not None and index-taken<=p['inducementWindowBars']
  okay=trend and t['sessionOk'] and t['volumeOk'] and (not p['requireInducement'] or recent)
  tg=0 if not okay else 2 if field(row,p,'htfDirectionField',nullable=True)==d and (t['source']>=1 or recent) else 1
 cool=last is None or index-last>=p['cooldownBars'];ta=bool(t and tg>=p['minimumGrade'] and cool)
 if ta:last=index
 if r:
  atr=field(row,p,'atrField',nullable=True);above=row[p['volumeAboveThresholdField']]
  if type(above)is not bool:raise ValueError('volume threshold boolean required')
  disp=(atr is not None and abs(number(row['close'])-number(row['open']))>=p['displacementAtr']*atr) or above
  okay=all(r[k] for k in ('sessionOk','volumeOk','trendOk','zoneOk'))
  rg=0 if not okay else 2 if r['source']>=1 and disp else 1
 ra=bool(r and rg>=p['minimumGrade'] and (last is None or index-last>=p['cooldownBars']) and not ta)
 if ra:last=index
 tb=bool(ta and t['direction']>0);ts=bool(ta and t['direction']<0);rb=bool(ra and r['direction']>0);rs=bool(ra and r['direction']<0)
 buy=(p['showTrend'] and tb) or (p['showReversal'] and rb);sell=(p['showTrend'] and ts) or(p['showReversal'] and rs)
 # The chart's target selection uses an accepted reversal regardless of its
 # display toggle, matching source order; arbitration prevents simultaneity.
 chosen=r if ra else t if ta else None
 evidence={'schemaVersion':'arbitratedSignal.v1','trendGrade':tg,'reversalGrade':rg,'accepted':chosen,'acceptedChannel':'reversal' if ra else 'trend' if ta else None,'isFillEvidence':False}
 return last,dict(zip(OUTPUTS,(tb,ts,rb,rs,buy,sell,evidence)))
def scan_graded_signal_arbitration(rows,config,checkpoint=None):return scan(rows,configuration(config,CONFIG_SPEC),name='graded_signal_arbitration@'+VERSION,initialize=lambda p:None,step=step,checkpoint=checkpoint)
