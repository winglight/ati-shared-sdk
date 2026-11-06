from copy import deepcopy
import pytest
from ati_shared_sdk.common.historical_runtime.bar_coverage import evaluate_bar_coverage
from ati_shared_sdk.common.market_data.coverage_diagnostics import coverage_diagnostics, CoverageAdmissionError

def row(missing=1):
    return {**evaluate_bar_coverage(expected_bars=200,observed_bars=200-missing),
        'datasetKey':'MNQ|1m','symbol':'MNQ','timeframe':'1m','instrumentId':'future.MNQ',
        'calendar':'CME_FUTURES','sessionProfile':'CME_US_CASH_RTH','session':'RTH','timezone':'America/New_York',
        'window':{'startTime':'2025-03-10T13:30:00Z','endTime':'2025-03-10T16:50:00Z'},'sessions':[]}
@pytest.mark.parametrize('labels',[{}, {'datasetVersion':None,'manifestHash':None}, {'datasetVersion':'old','manifestHash':'old-hash'}])
def test_optional_catalog_labels_do_not_block_real_diagnostics(labels):
    source={**row(),**labels};before=deepcopy(source)
    report=coverage_diagnostics([source])[0]
    assert report['missingRatio']==0.005 and report['coverageComplete'] is True
    assert source==before
    for key in ('datasetVersion','manifestHash'):
        assert (key in report)==isinstance(labels.get(key),str)

def test_failed_coverage_keeps_real_diagnostics_without_catalog_labels():
    error=CoverageAdmissionError([row(2)])
    assert error.diagnostics[0]['missingBars']==2
    assert 'expected=200' in str(error)
@pytest.mark.parametrize('field',['expectedBars','datasetKey','window'])
def test_missing_actual_counts_or_scope_still_rejected(field):
    source=row();del source[field]
    with pytest.raises((KeyError,ValueError,TypeError)):coverage_diagnostics([source])
