from datetime import UTC,datetime,timedelta
import pytest
from ati_shared_sdk.common.market_data.observed_coverage import ObservedCoverageAccumulator
from ati_shared_sdk.common.market_data.coverage_diagnostics import coverage_diagnostics,CoverageAdmissionError
T=datetime(2025,1,1,tzinfo=UTC)
@pytest.mark.parametrize('count',[None,0,1])
def test_unknown_completeness_diagnostics_are_not_calendar_admission(count):
 a=ObservedCoverageAccumulator(symbol='ANY',timeframe='5m',start=T,end=T+timedelta(days=1))
 if count:a.add_timestamps([T])
 row=a.finalize()
 if count is None:row['observedBars']=None
 row.update(redisKey='private:transport',contextProof={'private':'never expose'},observationManifestHash='a'*64)
 d=coverage_diagnostics([row])[0]
 assert d['observedBars']==d['receivedBars']==count
 assert d['expectedBars'] is d['missingBars'] is d['missingRatio'] is d['coverageComplete'] is None
 assert d['denominator']=='UNKNOWN'
 assert d['observationStatus']==('UNKNOWN' if count is None else 'OBSERVED')
 assert 'redisKey' not in d and 'contextProof' not in d and 'sessions' not in d
 assert d['observationManifestHash']=='a'*64
 assert '0.5%' not in str(CoverageAdmissionError([row]))

def test_corrupt_actual_diagnostic_not_silently_accepted():
 a=ObservedCoverageAccumulator(symbol='ANY',timeframe='5m',start=T,end=T+timedelta(days=1));row=a.finalize();row['observedBars']=-1
 with pytest.raises(ValueError):coverage_diagnostics([row])
