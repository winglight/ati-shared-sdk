"""Read-only session result forwarding, not an invented history-origin authority."""
import asyncio
import importlib.util
from pathlib import Path
from datetime import datetime, UTC
from unittest.mock import AsyncMock
import pytest

# Load candidate leaf with baseline SDK package dependencies, without copying or
# mutating the parent workspace. Production import path is unchanged.
path=Path(__file__).parents[1]/'src/ati_shared_sdk/common/market_data/query_client.py'
spec=importlib.util.spec_from_file_location('ati_shared_sdk.common.market_data._query_candidate',path)
module=importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name]=module
spec.loader.exec_module(module)

START=datetime(2025,1,1,tzinfo=UTC)
END=datetime(2025,1,2,tzinfo=UTC)
KEY='MNQ|5m'


def run(session):
    client=object.__new__(module.StudioMarketDataQueryClient)
    client._open_reference_session=AsyncMock(return_value=session)
    client._close_reference_session=AsyncMock()
    kwargs=dict(start=START,end=END,adjustment_view='raw',
        source_bindings={KEY:{'sourceVersionId':'source-1','manifestHash':'a'*64}})
    result=asyncio.run(client.validate_bound_source_window([('MNQ','5m')],**kwargs))
    client._open_reference_session.assert_awaited_once_with([('MNQ','5m')],
        **kwargs,require_complete_coverage=False,pin_source_identity=True,end_exclusive=True)
    client._close_reference_session.assert_awaited_once_with(session)
    return result


def test_source_origin_is_server_metadata_not_query_or_prepared_window():
    session={'sourceIdentityPinned':True,'endExclusive':True,'datasetProfiles':{KEY:'p'},
        'sourceDatasetVersions':{KEY:'source-1'},'sourceManifestHashes':{KEY:'a'*64},
        'sourceCoverageStartTimes':{KEY:'2019-05-06T22:00:00Z'},
        'datasetStartTimes':{KEY:'2024-12-31T15:00:00Z'},'startTime':START.isoformat()}
    result=run(session)
    assert result=={key:session[key] for key in ('sourceIdentityPinned','endExclusive','datasetProfiles',
        'sourceDatasetVersions','sourceManifestHashes','sourceCoverageStartTimes')}
    assert 'datasetStartTimes' not in result and 'startTime' not in result


@pytest.mark.parametrize('origin',[None,{}, {KEY:None}])
def test_missing_or_empty_source_metadata_never_infers_origin(origin):
    session={'sourceIdentityPinned':True,'datasetStartTimes':{KEY:START.isoformat()}}
    if origin is not None:session['sourceCoverageStartTimes']=origin
    result=run(session)
    assert result['sourceCoverageStartTimes']==origin
    assert result['sourceDatasetVersions'] is None and result['sourceManifestHashes'] is None


def test_open_failure_propagates_without_fake_receipt():
    client=object.__new__(module.StudioMarketDataQueryClient)
    client._open_reference_session=AsyncMock(side_effect=ValueError('source_manifest_mismatch'))
    client._close_reference_session=AsyncMock()
    with pytest.raises(ValueError,match='source_manifest_mismatch'):
        asyncio.run(client.validate_bound_source_window([('MNQ','5m')],start=START,end=END,
            adjustment_view='raw',source_bindings={}))
    client._close_reference_session.assert_not_awaited()


def test_legacy_flags_and_fields_are_forwarded_unchanged():
    client=object.__new__(module.StudioMarketDataQueryClient)
    session={'sourceIdentityPinned':False,'endExclusive':False,'sourceDatasetVersions':{KEY:'v'}}
    client._open_reference_session=AsyncMock(return_value=session)
    client._close_reference_session=AsyncMock()
    result=asyncio.run(client.validate_bound_source_window([('MNQ','5m')],start=START,end=END,
        adjustment_view='raw',source_bindings={},pin_source_identity=False,end_exclusive=False,
        require_complete_coverage=True))
    assert result['sourceIdentityPinned'] is False and result['endExclusive'] is False
    assert client._open_reference_session.await_args.kwargs['pin_source_identity'] is False
    assert client._open_reference_session.await_args.kwargs['require_complete_coverage'] is True
