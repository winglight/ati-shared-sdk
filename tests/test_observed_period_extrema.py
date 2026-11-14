from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json
import pytest
from ati_shared_sdk.common.strategy_semantics.observed_period_extrema import scan_observed_period_extrema as scan
from ati_shared_sdk.common.strategy_semantics.level_events import scan_period_extrema

def bars(starts):
 result=[]
 for i,start in enumerate(starts):
  t=datetime.fromisoformat(start.replace('Z','+00:00')) if isinstance(start,str)else start
  end=t+timedelta(minutes=5)
  result.append(dict(symbol='ANY',timeframe='5m',start=t.isoformat(),end=end.isoformat(),timestamp=end.isoformat(),open=10.,high=12.+i,low=8.-i,close=10.,is_closed=True))
 return result

def test_current_bar_start_not_previous_closed_htf_and_no_source_identity():
 r=bars(['2026-01-01T23:55Z','2026-01-02T00:00Z']);before=deepcopy(r)
 # Old source metadata is irrelevant and never relabelled.
 r[0]['periodIdentity']='provider_old';r[1]['periodIdentity']='provider_old'
 out,cp=scan(r,{})
 assert [x['periodGrouping']['groupKey']for x in out]==['2026-01-01','2026-01-02']
 assert out[1]['levelEvents']==[dict(level=12.,originBarIndex=0,side=1,sourceClass=3,kind='PH'),dict(level=8.,originBarIndex=0,side=-1,sourceClass=3,kind='PL')]
 assert out[1]['periodIdentity']=='provider_old'
 assert all(x['periodGrouping']['isSourceProvidedIdentity']is False for x in out)
 for a,b in zip(r,before):assert all(a[k]==b[k]for k in ('open','high','low','close','timestamp','start','end'))

@pytest.mark.parametrize('field',['timestamp','end'])
def test_available_timestamp_fallback_is_explicit(field):
 r=bars(['2026-01-01T23:55Z']);r[0].pop('start')
 if field=='end':r[0].pop('timestamp');r[0]['timestamp']=r[0]['end'] # canonical frame clock is still required
 out,_=scan(r,{'timeField':field})
 assert out[0]['periodGrouping']['groupKey']=='2026-01-02'
 assert out[0]['periodGrouping']['timeFieldUsed']==field
 auto,_=scan(r,{})
 assert auto[0]['periodGrouping']['timeFieldUsed']=='timestamp'

@pytest.mark.parametrize('zone,boundary,expected',[('UTC','00:00',['2026-01-05','2026-01-05']),('America/New_York','18:00',['2026-01-04','2026-01-05'])])
def test_configured_timezone_and_session_boundary(zone,boundary,expected):
 r=bars(['2026-01-05T22:55Z','2026-01-05T23:00Z'])
 out,_=scan(r,{'timezone':zone,'dayBoundary':boundary})
 assert [x['periodGrouping']['groupKey']for x in out]==expected

@pytest.mark.parametrize('week_start,keys',[(0,['2025-12-29','2026-01-05']),(6,['2026-01-04','2026-01-04'])])
def test_week_boundary_is_configured_not_exchange_claim(week_start,keys):
 out,_=scan(bars(['2026-01-04T23:55Z','2026-01-05T00:00Z']),{'period':'week','weekStartsOn':week_start})
 assert [x['periodGrouping']['groupKey']for x in out]==keys
 assert all(x['periodGrouping']['isExchangeCalendar']is False for x in out)

def test_dst_repeated_hour_and_gap_do_not_invent_periods_or_bars():
 r=bars(['2026-11-01T01:25:00-04:00','2026-11-01T01:25:00-05:00','2026-11-04T00:05:00-05:00'])
 out,_=scan(r,{'timezone':'America/New_York'})
 assert len(out)==3 and [len(x['levelEvents'])for x in out]==[0,0,2]
 assert out[2]['levelEvents'][0]['originBarIndex']==1

@pytest.mark.parametrize('period',['day','week'])
def test_json_restart_prefix_causality_and_config_hash(period):
 start=datetime(2026,1,1,tzinfo=timezone.utc);r=bars([start+timedelta(hours=12*i)for i in range(50)])
 config={'period':period};full,end=scan(r,config);a,cp=scan(r[:17],config);frozen=deepcopy(cp)
 b,restored=scan(r[17:],config,json.loads(json.dumps(cp)))
 assert a+b==full and restored==end and cp==frozen
 future=deepcopy(r);future[30]['high']=99999
 changed,_=scan(future,config);assert changed[:30]==full[:30]
 with pytest.raises(ValueError,match='configuration'):scan(r[17:],{**config,'timezone':'Asia/Shanghai'},cp)
 bad=deepcopy(r[17:]);bad[-1]['high']='NaN'
 with pytest.raises(ValueError):scan(bad,config,cp)
 assert cp==frozen

def test_legacy_explicit_column_contract_unchanged_and_v2_does_not_require_it():
 r=bars(['2026-01-01T00:00Z'])
 with pytest.raises(ValueError,match='authoritative period identity'):scan_period_extrema(r,{})
 assert len(scan(r,{})[0])==1

@pytest.mark.parametrize('config',[{'period':'month'},{'timeField':'dailyPreviousStart'},{'weekStartsOn':True},{'dayBoundary':'25:00'},{'provider':'anything'}])
def test_invalid_configuration_rejected(config):
 with pytest.raises((ValueError,TypeError)):scan([],config)


def test_cannot_group_from_future_or_inverted_bar_clock():
 r=bars(['2026-01-01T00:00Z']);r[0]['start']='2026-01-02T00:00Z'
 with pytest.raises(ValueError,match='interval'):scan(r,{})
 r=bars(['2026-01-01T00:00Z']);r[0]['availableAt']='2025-12-31T23:55Z'
 with pytest.raises(ValueError,match='availability'):scan(r,{})
 with pytest.raises(ValueError,match='too long'):scan([],{'highKind':'X'*129})


def test_fall_back_ambiguous_boundary_fires_once_without_identity_reversal():
 rows=bars(['2026-11-01T01:25:00-04:00','2026-11-01T01:45:00-04:00','2026-11-01T01:15:00-05:00','2026-11-01T01:45:00-05:00'])
 out,_=scan(rows,{'timezone':'America/New_York','dayBoundary':'01:30'})
 assert [r['periodGrouping']['groupKey']for r in out]==['2026-10-31','2026-11-01','2026-11-01','2026-11-01']
 assert [len(r['levelEvents'])for r in out]==[0,2,0,0]
 a,cp=scan(rows[:2],{'timezone':'America/New_York','dayBoundary':'01:30'})
 b,_=scan(rows[2:],{'timezone':'America/New_York','dayBoundary':'01:30'},json.loads(json.dumps(cp)))
 assert a+b==out

def test_spring_missing_boundary_shifts_by_gap_not_market_data():
 rows=bars(['2026-03-08T01:55:00-05:00','2026-03-08T03:25:00-04:00','2026-03-08T03:30:00-04:00'])
 out,_=scan(rows,{'timezone':'America/New_York','dayBoundary':'02:30'})
 assert [r['periodGrouping']['groupKey']for r in out]==['2026-03-07','2026-03-07','2026-03-08']
 assert len(out)==3 and [len(r['levelEvents'])for r in out]==[0,0,2]
 assert out[-1]['periodGrouping']['boundaryDstPolicy']=='first_occurrence_shift_forward_by_gap'
