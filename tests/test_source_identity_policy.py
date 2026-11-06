import asyncio
from copy import deepcopy
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.market_data.source_identity_policy import validate_source_identity_policy, record_source_observation

POLICY={'schemaVersion':'original-audit-source-policy.v1','mode':'CURRENT_READABLE_SOURCE_V1',
    'revision':1,'migrationId':'server_123','evidenceNamespace':'namespace_123'}


@pytest.mark.parametrize('bad',[{},dict(POLICY,mode='STRICT'),dict(POLICY,revision=True),
    dict(POLICY,revision=0),dict(POLICY,revision=1.1),dict(POLICY,evidenceNamespace=''),dict(POLICY,extra='x')])
def test_unknown_malformed_never_enables_policy(bad):
    with pytest.raises(ValueError,match='source_policy_invalid'):validate_source_identity_policy(bad)


def test_optional_policy_and_copying_typed_contract():
    assert validate_source_identity_policy(None) is None
    result=validate_source_identity_policy(POLICY);result['revision']=2
    assert POLICY['revision']==1


def test_actual_identity_and_warning_are_retained_not_old_input():
    req=SimpleNamespace(execution=SimpleNamespace(sourceIdentityPolicy=POLICY,
        sourceIdentityObservation={'warnings':['SECRET','FROZEN_CALENDAR_SOURCE_METADATA_CHANGED']}))
    manifest={'sourceDatasetVersions':{'MNQ|1m':'current'},'sourceManifestHashes':{'MNQ|1m':'a'*64}}
    record_source_observation(req,manifest)
    assert req.execution.sourceIdentityObservation['warnings']==['FROZEN_CALENDAR_SOURCE_METADATA_CHANGED']
    manifest['sourceDatasetVersions']['MNQ|1m']='mutated'
    assert req.execution.sourceIdentityObservation['sourceDatasetVersions']['MNQ|1m']=='current'


@pytest.mark.asyncio
async def test_new_policy_namespace_does_not_share_old_or_other_preparation(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('legacy_policy_fixtures',Path(__file__).with_name('test_legacy_identity_only_preparation.py'))
    fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
    load_pipeline_module,bridge_request,full_legacy_pin=fixture.load_pipeline_module,fixture.bridge_request,fixture.full_legacy_pin
    module=load_pipeline_module()
    pipeline=module.HistoricalMarketDataPipeline(query_client=object(),cache_reader=object())
    calls=[];release=asyncio.Event();ready=asyncio.Event()
    class Observed(Exception):pass
    async def materialize(*args,**kwargs):
        calls.append(kwargs)
        if len(calls)==3:ready.set()
        await release.wait();raise Observed
    monkeypatch.setattr(pipeline,'_prepare_with_history',materialize)
    # This test isolates single-flight identity, not the separately tested actual coverage reader.
    async def coverage(*args, **kwargs): return []
    monkeypatch.setattr(module, 'resolve_native_bar_coverage', coverage)
    monkeypatch.setattr(module, 'native_coverage_session', lambda request: 'RTH')
    requests=[bridge_request(full_legacy_pin()) for _ in range(4)]
    requests[1].execution.sourceIdentityPolicy=deepcopy(POLICY)
    requests[2].execution.sourceIdentityPolicy=deepcopy(POLICY)
    requests[3].execution.sourceIdentityPolicy=dict(POLICY,evidenceNamespace='namespace_new')
    tasks=[asyncio.create_task(pipeline.prepare(r,[('MNQ','5m')],require_complete_coverage=True)) for r in requests]
    try:
        await asyncio.wait_for(ready.wait(),2)
        assert len(calls)==3
    finally:
        release.set();results=await asyncio.gather(*tasks,return_exceptions=True)
    assert all(isinstance(result,Observed) for result in results)
    assert pipeline._active_preparations=={}


@pytest.mark.parametrize('mode', ['backtest', 'simulation'])
def test_actual_source_is_recorded_without_optional_migration(mode):
    req = SimpleNamespace(mode=mode, execution=SimpleNamespace())
    manifest = {'sourceDatasetVersions': {'MNQ|1m': 'current'},
                'sourceManifestHashes': {'MNQ|1m': 'current-hash'}}
    record_source_observation(req, manifest, warning='FROZEN_CALENDAR_SOURCE_METADATA_CHANGED')
    observation = req.execution.sourceIdentityObservation
    assert observation['policy'] is None
    assert observation['sourceDatasetVersions'] == manifest['sourceDatasetVersions']
    assert observation['sourceManifestHashes'] == manifest['sourceManifestHashes']
    assert observation['warnings'] == ['FROZEN_CALENDAR_SOURCE_METADATA_CHANGED']
    manifest['sourceDatasetVersions']['MNQ|1m'] = 'later'
    assert observation['sourceDatasetVersions']['MNQ|1m'] == 'current'
