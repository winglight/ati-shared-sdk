from datetime import datetime,timedelta,timezone
from copy import deepcopy
import unittest
from ati_shared_sdk.common.strategy_semantics.level_events import scan_session_extrema,scan_period_extrema
from ati_shared_sdk.common.strategy_semantics.confirmed_pivots import scan_confirmed_pivots

def rows(count=7,start='2026-11-01T05:00:00+00:00',minutes=30):
 t=datetime.fromisoformat(start)
 return [dict(symbol='TEST',timeframe=f'{minutes}m',timestamp=(t+timedelta(minutes=minutes*i)).isoformat(),start=(t+timedelta(minutes=minutes*i)).isoformat(),end=(t+timedelta(minutes=minutes*(i+1))).isoformat(),open=3,high=5+i,low=2,close=3,volume=1,is_closed=True,periodIdentity='A' if i<3 else 'B') for i in range(count)]

class Tests(unittest.TestCase):
 def test_session_exit_order_and_dst(self):
  cfg={'timezone':'America/New_York','sessions':[{'name':'A','start':'01:00','end':'02:00','enabled':True}]}
  out,_=scan_session_extrema(rows(),cfg)
  # Both repeated 01:00 hours belong to session; 02:00 local is 07:00Z.
  self.assertEqual([r['anyIn'] for r in out[:5]],[True,True,True,True,False])
  self.assertEqual([e['side'] for e in out[4]['levelEvents']],[1,-1])
  self.assertEqual(out[4]['levelEvents'][0]['originBarIndex'],3)
  self.assertEqual(out[4]['levelEvents'][1]['originBarIndex'],0)
 def test_session_overnight(self):
  cfg={'timezone':'America/New_York','sessions':[{'name':'Asia','start':'20:00','end':'00:00','enabled':True}]}
  out,_=scan_session_extrema(rows(6,'2026-11-02T01:00:00+00:00',60),cfg)
  self.assertEqual([r['anyIn'] for r in out],[True]*4+[False]*2)
  self.assertEqual(len(out[4]['levelEvents']),2)
 def test_timeframe_disable_and_no_invented_open(self):
  cfg={'sessions':[{'name':'A','start':'00:00','end':'00:00','enabled':True}]}
  out,_=scan_session_extrema(rows(2,minutes=120),cfg)
  self.assertFalse(out[0]['anySessOn'])
  r=rows(1);del r[0]['start']
  out,_=scan_session_extrema(r,cfg)
  self.assertTrue(out[0]['anySessOn'])
  self.assertNotIn('start',out[0])
 def test_period_requires_authoritative_identity(self):
  r=rows();out,_=scan_period_extrema(r,{'highKind':'PDH','lowKind':'PDL'})
  self.assertEqual([e['kind'] for e in out[3]['levelEvents']],['PDH','PDL'])
  self.assertEqual(out[3]['levelEvents'][0]['level'],7)
  del r[0]['periodIdentity']
  with self.assertRaises(ValueError):scan_period_extrema(r,{})
 def test_chunk_isolation_and_atomicity(self):
  cfg={'sessions':[{'name':'A','start':'05:00','end':'06:00','enabled':True}]}
  for scan,config in [(scan_session_extrema,cfg),(scan_period_extrema,{}),(scan_confirmed_pivots,{'leftBars':1,'rightBars':1})]:
   full,state=scan(rows(),config);a,cp=scan(rows()[:3],config);b,end=scan(rows()[3:],config,cp)
   self.assertEqual(full,a+b);self.assertEqual(state,end)
   original=deepcopy(cp)
   bad=rows()[3:];bad[-1]['high']='NaN'
   with self.assertRaises(ValueError):scan(bad,config,cp)
   self.assertEqual(cp,original)
 def test_closed_aliases(self):
  for field in ('closed','confirmed','isClosed','is_closed'):
   for scan in (scan_session_extrema,scan_period_extrema,scan_confirmed_pivots):
    r=rows(1);r[0][field]=False
    with self.subTest(field=field,scan=scan),self.assertRaises(ValueError):scan(r,{})
 def test_pivot_rightmost_tie_and_confirmation_delay(self):
  r=rows(5)
  for bar,h in zip(r,[4,6,6,4,3]):bar['high']=h
  out,_=scan_confirmed_pivots(r,{'leftBars':1,'rightBars':1,'emitEvents':True})
  self.assertEqual([v['pivotHigh'] for v in out],[None,None,None,6,None])
  self.assertEqual(out[3]['pivotHighOriginBarIndex'],2)
 def test_event_append_and_no_fake_null_events(self):
  r=rows(3);old={'level':None,'originBarIndex':0,'side':1,'sourceClass':0,'kind':''}
  for bar in r:bar['levelEvents']=[old]
  out,_=scan_confirmed_pivots(r,{'leftBars':1,'rightBars':1,'emitEvents':True})
  self.assertEqual(out[0]['levelEvents'],[old])
  self.assertEqual(out[2]['levelEvents'],[old])
 def test_checkpoint_parameters_and_ordinal(self):
  _,cp=scan_confirmed_pivots(rows(2),{'leftBars':1,'rightBars':1})
  with self.assertRaises(ValueError):scan_confirmed_pivots(rows()[2:],{'leftBars':2,'rightBars':1},cp)
  r=rows()[2:];r[0]['barIndex']=0
  with self.assertRaises(ValueError):scan_confirmed_pivots(r,{'leftBars':1,'rightBars':1},cp)

 def test_four_sessions_day_week_pivot_exact_append_order(self):
  r=rows(3,'2026-11-02T00:00:00+00:00')
  for i,bar in enumerate(r):
   bar.update(high=[4,6,4][i],low=[2,1,2][i],day='A' if i<2 else 'B',week='W1' if i<2 else 'W2')
  r,_=scan_session_extrema(r,{'sessions':[{'name':str(i),'start':'00:00','end':'01:00','enabled':True} for i in range(4)]})
  r,_=scan_period_extrema(r,{'periodColumn':'day','highKind':'PDH','lowKind':'PDL'})
  r,_=scan_period_extrema(r,{'periodColumn':'week','highKind':'PWH','lowKind':'PWL'})
  r,_=scan_confirmed_pivots(r,{'leftBars':1,'rightBars':1,'emitEvents':True})
  events=r[-1]['levelEvents']
  self.assertEqual(len(events),14)
  self.assertEqual([e['sourceClass'] for e in events],[2]*8+[3]*4+[0]*2)
  self.assertEqual([e['side'] for e in events],[1,-1]*7)
  self.assertEqual([e['kind'] for e in events][-6:],['PDH','PDL','PWH','PWL','BSL','SSL'])

 def test_truncated_pivot_checkpoint_rejected(self):
  cfg={'leftBars':2,'rightBars':2}
  _,cp=scan_confirmed_pivots(rows(3),cfg)
  next(iter(cp['partitions'].values()))['data'].pop()
  with self.assertRaises(ValueError):scan_confirmed_pivots(rows()[3:],cfg,cp)

 def test_inherited_decimal_event_is_canonical_number(self):
  from decimal import Decimal
  for value in ('2.5',Decimal('2.5')):
   r=rows(1);r[0]['levelEvents']=[{'level':value,'originBarIndex':0,'side':1,'sourceClass':0,'kind':'H'}]
   for scan in (scan_session_extrema,scan_period_extrema,scan_confirmed_pivots):
    out,_=scan(r,{})
    self.assertEqual(out[0]['levelEvents'][0]['level'],2.5)
    self.assertIs(type(out[0]['levelEvents'][0]['level']),float)
   self.assertEqual(r[0]['levelEvents'][0]['level'],value)

if __name__=='__main__':unittest.main()
