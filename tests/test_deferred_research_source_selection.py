from copy import deepcopy
from datetime import datetime,timezone
from types import SimpleNamespace as NS
import pytest
from ati_shared_sdk.common.market_data.coverage_contract import request_bar_coverage_fields,validate_snapshot_bar_coverage
from ati_shared_sdk.common.market_data.preparation import validate_request_research_bar_coverage
from ati_shared_sdk.common.market_data.research_coverage import BAR_COVERAGE_POLICY

def selection():
    start,end='2025-01-02T00:00:00Z','2025-01-03T00:00:00Z'
    rows=[dict(schemaVersion='research-observed-coverage.v1',coverageBasis='OBSERVED_TIMESTAMPS',observationStatus='UNKNOWN',
        datasetKey='MNQ|'+t,symbol='MNQ',timeframe=t,coverageRole=role,window=dict(startTime=start,endTime=end),
        observedBars=None,expectedBars=None,missingBars=None,missingRatio=None,coverageComplete=None)
        for t,role in [('5m','PRIMARY'),('1h','HIGHER_CONTEXT')]]
    return dict(startTime=start,endTime=end,timeframe='5m',datasets=[dict(symbol=r['symbol'],timeframe=r['timeframe']) for r in rows],
        references=[dict(datasetKey=r['datasetKey'],coverageRole=r['coverageRole'],requestedWindow=(dict(startTime='2025-01-01T00:00:00Z',endTime=end) if r['coverageRole']=='HIGHER_CONTEXT' else r['window'])) for r in rows],
        sourceBarCoverage=rows,barCoveragePolicy=deepcopy(BAR_COVERAGE_POLICY),datasetRoles={r['datasetKey']:r['coverageRole'] for r in rows},
        contextHistoryRequirements={'MNQ|1h':2},contextEvaluationStartTime=start,
        contextSourceWindows={'MNQ|1h':dict(startTime='2025-01-01T00:00:00Z',endTime=end)})

@pytest.mark.parametrize('explicit',[False,True])
def test_selection_construction_does_not_certify_actual_context(explicit):
    snapshot=selection();snapshot['coverageDeferredToReplay']=explicit
    original=deepcopy(snapshot)
    fields=request_bar_coverage_fields(snapshot)
    assert snapshot==original
    assert fields['researchContextHistoryRequirements']=={'MNQ|1h':2}
    request=NS(start_time=datetime(2025,1,2,tzinfo=timezone.utc),end_time=datetime(2025,1,3,tzinfo=timezone.utc),timeframe='5m',
        execution=NS(**fields),market_data_snapshot_locator=None)
    with pytest.raises(ValueError):validate_request_research_bar_coverage(request)


def test_direct_snapshot_validation_still_requires_actual_context_without_deferral():
    with pytest.raises(ValueError):validate_snapshot_bar_coverage(selection())


def test_deferred_selection_does_not_hide_changed_roles_or_scope():
    for mutate in (lambda s:s['datasetRoles'].update({'MNQ|1h':'PRIMARY'}),
                   lambda s:s['sourceBarCoverage'][0]['window'].update(endTime='2025-01-02T01:00:00Z')):
        snapshot=selection();snapshot['coverageDeferredToReplay']=True;mutate(snapshot)
        with pytest.raises(ValueError):request_bar_coverage_fields(snapshot)
