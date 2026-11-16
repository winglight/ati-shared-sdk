import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient, StudioMarketDataQueryError
from ati_shared_sdk.common.market_data.preparation import validate_request_source_bindings, _validate_bound_source_manifest
from ati_shared_sdk.common.market_data.references import encode_reference_locator
from ati_shared_sdk.common.market_data.source_identity_policy import record_source_observation

START = datetime(2024, 1, 1, tzinfo=timezone.utc)
END = datetime(2024, 2, 1, tzinfo=timezone.utc)

@pytest.mark.parametrize('binding', [
    {'sourceVersionId': 'missing-old-version'},
    {'sourceVersionId': 'old-version', 'datasetId': 'old-catalog-id'},
    {'datasetId': 'old-catalog-id'},
])
def test_query_keeps_requested_annotations_and_returns_actual_metadata(binding):
    client = StudioMarketDataQueryClient(service_secret='test-only')
    actual = {'sessionId': 's', 'endExclusive': True,
              'datasetProfiles': {'MNQ|5m': {'sourceVersionId': 'actual-readable'}},
              'sourceDatasetVersions': {'MNQ|5m': 'actual-content'},
              'sourceManifestHashes': {'MNQ|5m': 'actual-hash'}}
    client._request = AsyncMock(side_effect=[deepcopy(actual), {}])
    bindings = {'MNQ|5m': binding}
    result = asyncio.run(client.validate_bound_source_window(
        [('MNQ','5m')], start=START, end=END, adjustment_view='raw', source_bindings=bindings))
    payload = client._request.call_args_list[0].kwargs['json']
    assert payload['datasets'] == [{'symbol':'MNQ','timeframe':'5m', **binding}]
    assert payload['startTime'] == START.isoformat()
    assert payload['endTime'] == END.isoformat()
    assert payload['endExclusive'] is True
    assert result['datasetProfiles'] == actual['datasetProfiles']
    assert result['sourceDatasetVersions'] == actual['sourceDatasetVersions']
    assert bindings == {'MNQ|5m': binding}

@pytest.mark.parametrize('error', [PermissionError('denied'), StudioMarketDataQueryError('dataset is missing'), TimeoutError('timeout')])
def test_real_transport_and_data_errors_not_masked(error):
    client = StudioMarketDataQueryClient(service_secret='test-only')
    client._request = AsyncMock(side_effect=error)
    with pytest.raises(type(error), match=str(error)):
        asyncio.run(client.validate_bound_source_window([('MNQ','5m')], start=START,end=END,
            adjustment_view='raw',source_bindings={'MNQ|5m':{'sourceVersionId':'old'}}))
    assert client._request.call_count == 1

@pytest.mark.parametrize('binding',[{'sourceVersionId':'old'}, {'datasetId':'old-id'}])
def test_prepared_source_records_actual_not_requested_catalog(binding):
    manifest = {'endExclusive':True,'datasetProfiles':{'MNQ|5m':{'sourceVersionId':'actual'}},
        'sourceDatasetVersions':{'MNQ|5m':'actual'},'sourceManifestHashes':{'MNQ|5m':'hash'}}
    request=SimpleNamespace(market_data_source_bindings={'MNQ|5m':binding},
        market_data_snapshot_locator=encode_reference_locator(manifest), execution=SimpleNamespace())
    assert validate_request_source_bindings(request)=={'MNQ|5m':binding}
    record_source_observation(request, manifest)
    assert request.execution.sourceIdentityObservation['sourceDatasetVersions']=={'MNQ|5m':'actual'}
    assert request.market_data_source_bindings=={'MNQ|5m':binding}

@pytest.mark.parametrize('bindings',[{'MNQ|5m':{'sourceVersionId':42}}, {'MNQ|5m':{'sourceVersionId':''}}, {'MNQ|5m':{'path':'/arbitrary'}}, {'MNQ':{'sourceVersionId':'v'}}])
def test_invalid_annotation_structure_rejected(bindings):
    with pytest.raises(ValueError,match='market_data_source_binding_invalid'):
        validate_request_source_bindings(SimpleNamespace(market_data_source_bindings=bindings))

@pytest.mark.parametrize('value',[None,False])
def test_half_open_boundary_not_removed(value):
    with pytest.raises(ValueError,match='manifest_mismatch'):
        _validate_bound_source_manifest({'endExclusive':value},{'MNQ|5m':{'sourceVersionId':'old'}})
