"""Independent imperative reference of Pine source lines 386-748.

Test-only. No SDK kernels imported; variable names/order follow the original.
Consumes confirmed pivot/sweep inputs to isolate lifecycle and signal semantics.
"""
from copy import deepcopy
class SourceReference:
 def __init__(self,*,trend_mode='Close back inside',rev_mode='Internal CHoCH',cooldown=5):
  self.shLv=self.slwLv=self.dsHi=self.dsLo=self.iHiLv=self.iLoLv=None
  self.shUsed=self.slwUsed=True;self.msDir=0;self.idmDir=0;self.armBar=self.idmLv=self.idmBullBar=self.idmBearBar=None
  self.hist=[];self.totalVolume=0.;self.prevVolAvg=None;self.p=None;self.r=None;self.lastSigBar=None
  self.trend_mode=trend_mode;self.rev_mode=rev_mode;self.cooldown=cooldown
  self.tLive=False;self.tDir=0;self.slLv=None;self.tpLv=[];self.tpHit=[]
 def run(self,x,i):
  h,l,c,o=x['high'],x['low'],x['close'],x['open'];atr=x['atr'];ph=x['structurePivotHigh'];pl=x['structurePivotLow']
  if ph is not None:self.shLv=ph;self.shUsed=False
  if pl is not None:self.slwLv=pl;self.slwUsed=False
  evChoch=evBos=brokeUp=brokeDn=False
  if not self.shUsed and c>self.shLv:
   evChoch=self.msDir==-1;evBos=not evChoch;brokeUp=True;self.msDir=1;self.shUsed=True
  if not self.slwUsed and c<self.slwLv:
   evChoch=self.msDir==1;evBos=not evChoch;brokeDn=True;self.msDir=-1;self.slwUsed=True
  if ph is not None:self.dsHi=ph
  elif self.dsHi is not None and h>self.dsHi:self.dsHi=h
  if pl is not None:self.dsLo=pl
  elif self.dsLo is not None and l<self.dsLo:self.dsLo=l
  self.hist=(self.hist+[(h,l)])[-100:]
  useLb=self.dsHi is None or self.dsLo is None
  pdHi=max(a for a,b in self.hist)if useLb else self.dsHi;pdLo=min(b for a,b in self.hist)if useLb else self.dsLo
  pdPos=max(0.,min(1.,(c-pdLo)/(pdHi-pdLo)))if pdHi>pdLo else .5
  pdZone=-1 if pdPos>.6 else 1 if pdPos<.4 else 0
  iph=x['internalPivotHigh'];ipl=x['internalPivotLow']
  if iph is not None:self.iHiLv=iph
  if ipl is not None:self.iLoLv=ipl
  if brokeUp or brokeDn:self.idmDir=1 if brokeUp and not brokeDn else -1 if brokeDn and not brokeUp else 0;self.armBar=i;self.idmLv=None
  newIdm=ipl if self.idmDir==1 else iph if self.idmDir==-1 else None
  if newIdm is not None and self.armBar is not None and i-3>self.armBar:self.idmLv=newIdm
  evBull=evBear=False
  if self.idmDir and self.idmLv is not None and(l<self.idmLv if self.idmDir>0 else h>self.idmLv):
   if self.idmDir>0:evBull=True;self.idmBullBar=i
   else:evBear=True;self.idmBearBar=i
   self.idmDir=0;self.idmLv=None
  self.totalVolume+=x['volume']or 0;hasVol=self.totalVolume>0
  volAbove=x['volume'] is not None and x['volume']>=(self.prevVolAvg or 0)*1.2
  vOk=not hasVol or volAbove;self.prevVolAvg=x['volumeAverage']
  pool=x['liquidityValue'];swDir=1 if pool['up']>=0 and pool['down']<0 else -1 if pool['down']>=0 and pool['up']<0 else 0
  rvDir=1 if pool['revUp']>=0 and pool['revDown']<0 else -1 if pool['revDown']>=0 and pool['revUp']<0 else 0
  # Deliberately independent imperative branches matching Pine confirmation.
  fire=None
  if swDir:
   key='up' if swDir>0 else 'down';ext=l if swDir>0 else h
   cand={'direction':swDir,'source':pool[key],'kind':pool[key+'Level']['kind'],'extreme':ext,'sweepBar':i,'sessionOk':True,'volumeOk':vOk,'trendOk':True,'zoneOk':True}
   if self.trend_mode=='Close back inside':fire=cand;self.p=None
   else:
    trigger=(h if swDir>0 else l)
    if self.trend_mode=='Internal CHoCH':
     if swDir>0 and self.iHiLv is not None and self.iHiLv>c:trigger=self.iHiLv
     if swDir<0 and self.iLoLv is not None and self.iLoLv<c:trigger=self.iLoLv
    self.p={**cand,'trigger':trigger}
  elif self.p:
   if i-self.p['sweepBar']>5 or(l<self.p['extreme']if self.p['direction']>0 else h>self.p['extreme']):self.p=None
   elif c>self.p['trigger']if self.p['direction']>0 else c<self.p['trigger']:fire=deepcopy(self.p);fire.pop('trigger');self.p=None
  grade=0
  if fire:
   d=fire['direction'];taken=self.idmBullBar if d>0 else self.idmBearBar
   recent=taken is not None and i-taken<=30
   okay=self.msDir==d and fire['sessionOk'] and fire['volumeOk']
   grade=0 if not okay else 2 if x['higherTimeframeDirection']==d and(fire['source']>=1 or recent)else 1
  cool=self.lastSigBar is None or i-self.lastSigBar>=self.cooldown
  sigBuy=bool(fire and fire['direction']>0 and grade>=1 and cool);sigSell=bool(fire and fire['direction']<0 and grade>=1 and cool)
  if sigBuy or sigSell:self.lastSigBar=i
  revFire=None
  if rvDir:
   key='revUp'if rvDir>0 else 'revDown';ext=l if rvDir>0 else h
   cand={'direction':rvDir,'source':pool[key],'kind':pool[key+'Level']['kind'],'extreme':ext,'sweepBar':i,'sessionOk':True,'volumeOk':vOk,'trendOk':self.msDir==-rvDir,'zoneOk':pdZone>0 if rvDir>0 else pdZone<0}
   if self.rev_mode=='Close back inside':revFire=cand;self.r=None
   else:
    trigger=h if rvDir>0 else l
    if self.rev_mode=='Internal CHoCH':
     if rvDir>0 and self.iHiLv is not None and self.iHiLv>c:trigger=self.iHiLv
     if rvDir<0 and self.iLoLv is not None and self.iLoLv<c:trigger=self.iLoLv
    self.r={**cand,'trigger':trigger}
  elif self.r:
   if i-self.r['sweepBar']>10 or(l<self.r['extreme']if self.r['direction']>0 else h>self.r['extreme']):self.r=None
   elif c>self.r['trigger']if self.r['direction']>0 else c<self.r['trigger']:revFire=deepcopy(self.r);revFire.pop('trigger');self.r=None
  rGrade=0
  if revFire:
   okay=all(revFire[k]for k in('sessionOk','volumeOk','trendOk','zoneOk'))
   disp=(atr is not None and abs(c-o)>=atr)or(hasVol and volAbove)
   rGrade=0 if not okay else 2 if revFire['source']>=1 and disp else 1
  coolR=(self.lastSigBar is None or i-self.lastSigBar>=self.cooldown)and not sigBuy and not sigSell
  revBuy=bool(revFire and revFire['direction']>0 and rGrade>=1 and coolR);revSell=bool(revFire and revFire['direction']<0 and rGrade>=1 and coolR)
  if revBuy or revSell:self.lastSigBar=i
  target=stop=False
  if self.tLive:
   allHit=True
   for k,lv in enumerate(self.tpLv):
    if not self.tpHit[k]:
     if lv is not None and(h>=lv if self.tDir>0 else l<=lv):self.tpHit[k]=True;target=True
     else:allHit=False
   if not allHit and self.slLv is not None and(l<=self.slLv if self.tDir>0 else h>=self.slLv):stop=True;allHit=True
   if allHit:self.tLive=False
  buy=sigBuy or revBuy;sell=sigSell or revSell
  if buy or sell:
   self.tDir=1 if buy else -1;chosen=revFire if revBuy or revSell else fire
   sl=None if atr is None else chosen['extreme']-self.tDir*.25*atr
   risk=None if sl is None else max(abs(c-sl),atr*.25)
   self.slLv=None if risk is None else c-self.tDir*risk;self.tpLv=[None if risk is None else c+self.tDir*k*risk for k in(1,2,3)];self.tpHit=[False]*3;self.tLive=True
  return {'structureDirection':self.msDir,'structureBrokeUp':brokeUp,'structureBrokeDown':brokeDn,'structureChoch':evChoch,'structureBos':evBos,'dealingHigh':pdHi,'dealingLow':pdLo,'dealingPosition':pdPos,'dealingZone':pdZone,'internalHigh':self.iHiLv,'internalLow':self.iLoLv,'inducementDirection':self.idmDir,'inducementLevel':self.idmLv,'inducementBullBar':self.idmBullBar,'inducementBearBar':self.idmBearBar,'inducementBullEvent':evBull,'inducementBearEvent':evBear,'hasVolume':hasVol,'volumeEligible':vOk,'volumeAboveThreshold':hasVol and volAbove,'trendBuy':sigBuy,'trendSell':sigSell,'reversalBuy':revBuy,'reversalSell':revSell,'tradeBuy':buy,'tradeSell':sell,'targetTouched':target,'stopTouched':stop,'trendGrade':grade,'reversalGrade':rGrade,'targetState':{'live':self.tLive,'direction':self.tDir,'stop':self.slLv,'targets':deepcopy(self.tpLv),'hits':deepcopy(self.tpHit)}}
