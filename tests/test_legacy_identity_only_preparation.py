"""SDK identity-only pin must not change legacy endpoint/warmup semantics."""
import ast
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import pytest

from ati_shared_sdk.common.market_data import preparation as _production_preparation
SOURCE=Path(_production_preparation.__file__)


def patched_method():
    from ati_shared_sdk.common.market_data import preparation
    tree=ast.parse(SOURCE.read_text())
    node=next(n for cls in tree.body if isinstance(cls,ast.ClassDef) for n in cls.body
        if isinstance(n,ast.AsyncFunctionDef) and n.name=='_prepare_with_history')
    module=ast.Module(body=[ast.ImportFrom(module='__future__',names=[ast.alias(name='annotations')],level=0),node],type_ignores=[])
    ast.fix_missing_locations(module)
    ns=dict(vars(preparation));exec(compile(module,str(SOURCE),'exec'),ns)
    return ns['_prepare_with_history']


@pytest.mark.asyncio
@pytest.mark.parametrize('pin',[False,True])
async def test_real_history_preparation_only_adds_source_pin_not_endexclusive(pin):
    class Observed(Exception): pass
    calls=[]
    async def refs(*a,**kwargs):calls.append(kwargs);raise Observed
    pipeline=SimpleNamespace(_prepare_references=refs)
    start=datetime(2020,1,1,tzinfo=timezone.utc);end=datetime(2025,12,31,tzinfo=timezone.utc)
    with pytest.raises(Observed):
        await patched_method()(pipeline,[('MNQ','5m')],start_times={},default_start=start,end=end,
            require_complete_coverage=True,required_coverage_start=start,required_coverage_end=end,
            history_requirements={},source_identity_only_pin=pin)
    assert calls[0].get('pin_source_identity',False) is pin
    assert 'dataset_end_exclusive' not in calls[0]
    assert calls[0]['default_start']==start and calls[0]['end']==end
    assert calls[0]['require_complete_coverage'] is True
    assert 'source_bindings' not in calls[0]


def test_preparation_cache_separates_pin_identity_without_changing_unpinned_key():
    tree=ast.parse(SOURCE.read_text())
    prepare=next(n for cls in tree.body if isinstance(cls,ast.ClassDef) for n in cls.body
        if isinstance(n,ast.AsyncFunctionDef) and n.name=='prepare')
    key=next(n.value for n in ast.walk(prepare) if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='key' for t in n.targets))
    first=key.elts[0]
    # Evaluate the exact cache-key identity component from production source.
    expr=ast.Expression(body=ast.Tuple(elts=[first],ctx=ast.Load()));ast.fix_missing_locations(expr)
    import json
    evaluate=lambda pin:eval(compile(expr,str(SOURCE),'eval'),{'legacy_catalog_pin':pin,'json':json})
    assert evaluate(None)==()
    assert evaluate({'sourceArtifactContentHash':'a'}) != evaluate({'sourceArtifactContentHash':'b'})
    assert evaluate({'x':1,'y':2})==evaluate({'y':2,'x':1})


def load_pipeline_module():
    """Load the complete production module, not an extracted prepare method."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('sdk_legacy_pin_preparation_under_test', SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def full_legacy_pin(checksum='b'):
    return {'schemaVersion':'original-audit-legacy-catalog-source-pin.v1',
        'sourceArtifactId':'artifact_original', 'sourceArtifactContentHash':'a'*64,
        'adjustmentView':'qfq_split',
        'requestedWindow':{'startTime':'2020-01-01T00:00:00Z','endTime':'2026-10-05T23:59:59Z'},
        'references':[{'datasetKey':'MNQ|5m','datasetId':'bars:future.MNQ:5m:raw',
            'datasetVersion':'mdv-original','checksum':checksum*64}]}


def bridge_request(pin):
    from ati_shared_sdk.common.historical_runtime.models import StudioBacktestExecutionConfig
    return SimpleNamespace(
        execution=StudioBacktestExecutionConfig.model_validate(
            {} if pin is None else {'legacyCatalogSourcePin':pin}),
        start_time=datetime(2020,1,1,tzinfo=timezone.utc),
        end_time=datetime(2025,12,31,tzinfo=timezone.utc),
        symbols=['MNQ'],timeframe='5m',market_data_snapshot_locator=None,
        market_data_source_bindings={},market_data_warmup_source_bindings={},
        market_data_adjustment_view=None,historical_bar_model=None,
        worker_context={},workflow_snapshot=None)


@pytest.mark.asyncio
async def test_public_prepare_bridges_identity_only_flag_and_segregates_inflight_pin(monkeypatch):
    """Execute real public prepare, validation, key and single-flight dispatch.

    Only the history/materialization boundary is replaced: no transport or engine
    runs. Two full pins differ in a nested reference checksum, not just a marker.
    An identical concurrent pin must share; a different full pin must not share.
    """
    import asyncio
    from copy import deepcopy
    module=load_pipeline_module()
    pipeline=module.HistoricalMarketDataPipeline(query_client=object(),cache_reader=object())
    calls=[]; release=asyncio.Event(); all_started=asyncio.Event()
    class MaterializationObserved(Exception):pass
    async def materialize(datasets,**kwargs):
        calls.append((datasets,kwargs))
        if len(calls)==3:all_started.set()
        await release.wait()
        raise MaterializationObserved('stop at the materialization boundary')
    monkeypatch.setattr(pipeline,'_prepare_with_history',materialize)
    # This test isolates single-flight identity, not the separately tested actual coverage reader.
    async def coverage(*args, **kwargs): return []
    monkeypatch.setattr(module, 'resolve_native_bar_coverage', coverage)
    monkeypatch.setattr(module, 'native_coverage_session', lambda request: 'RTH')
    pin=full_legacy_pin()
    requests=[bridge_request(pin),bridge_request(deepcopy(pin)),
        bridge_request(full_legacy_pin('c')),bridge_request(None)]
    jobs=[asyncio.create_task(pipeline.prepare(req,[('MNQ','5m')],
        require_complete_coverage=True)) for req in requests]
    try:
        await asyncio.wait_for(all_started.wait(),timeout=2)
        assert len(pipeline._active_preparations)==3
        assert len(calls)==3
        assert sorted(kwargs['source_identity_only_pin'] for _,kwargs in calls)==[False,True,True]
        for datasets,kwargs in calls:
            assert datasets==[('MNQ','5m')]
            assert kwargs['pinned_read'] is False
            assert kwargs['source_bindings']=={}
            assert kwargs['default_start']==requests[0].start_time
            assert kwargs['end']==requests[0].end_time
            assert kwargs['require_complete_coverage'] is False
            assert kwargs['end_times']=={}
    finally:
        release.set()
        results=await asyncio.gather(*jobs,return_exceptions=True)
    assert all(isinstance(result,MaterializationObserved) for result in results), results
    assert pipeline._active_preparations=={}
