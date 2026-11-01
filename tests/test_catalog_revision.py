"""Attempt-local revision is only a compact key after full catalog inspection."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pytest
from ati_shared_sdk.common.workflow_runtime import computation_runtime_cache as cache


def test_equal_token_reuses_revision_but_aba_and_same_fingerprint_changes_do_not(monkeypatch):
    value=[('A',)]
    monkeypatch.setattr(cache,'runtime_catalog_token',lambda:value[0])
    holder=cache._PlanCache();calls=[]
    def getter():
        calls.append(1)
        return {'fingerprint':'same'}
    first=holder.catalog_fingerprint(getter)[1]
    assert holder.catalog_fingerprint(getter)[1] is first and len(calls)==1
    value[0]=('B',)
    second=holder.catalog_fingerprint(getter)[1]
    assert second is not first
    value[0]=('A',)
    third=holder.catalog_fingerprint(getter)[1]
    assert third is not first and third is not second and len(calls)==3
    holder.close()
    assert holder.catalog_observation is None


def test_full_token_read_on_every_hit_and_custom_none_never_revision_hit(monkeypatch):
    token=[('A',)];reads=[];calls=[]
    def observe():
        reads.append(1);return token[0]
    monkeypatch.setattr(cache,'runtime_catalog_token',observe)
    holder=cache._PlanCache()
    def getter():
        calls.append(1);return {'fingerprint':'same'}
    first=holder.catalog_fingerprint(getter)[1]
    before=len(reads)
    assert holder.catalog_fingerprint(getter)[1] is first and len(reads)==before+1
    token[0]=None
    assert holder.catalog_fingerprint(getter)==('same',None)
    assert holder.catalog_fingerprint(getter)==('same',None)
    assert len(calls)==3


def test_concurrent_equal_observers_share_revision(monkeypatch):
    monkeypatch.setattr(cache,'runtime_catalog_token',lambda:('stable',))
    holder=cache._PlanCache();barrier=Barrier(2)
    def getter():
        barrier.wait(timeout=5);return {'fingerprint':'same'}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(holder.catalog_fingerprint,getter) for _ in range(2)]
        results=[f.result(timeout=5) for f in futures]
    assert results[0][1] is results[1][1]


def test_mutation_during_catalog_read_does_not_publish_revision(monkeypatch):
    token=[('old',)]
    monkeypatch.setattr(cache,'runtime_catalog_token',lambda:token[0])
    holder=cache._PlanCache()
    def getter():
        token[0]=('new',);return {'fingerprint':'old'}
    fingerprint, key=holder.catalog_fingerprint(getter)
    assert fingerprint=='old' and key==('old',)
    assert holder.catalog_observation is None


def test_exception_and_closed_cache_never_publish_revision(monkeypatch):
    monkeypatch.setattr(cache,'runtime_catalog_token',lambda:('stable',))
    holder=cache._PlanCache()
    def failed():
        raise RuntimeError('catalog failed')
    with pytest.raises(RuntimeError,match='catalog failed'):
        holder.catalog_fingerprint(failed)
    assert holder.catalog_observation is None
    holder.close()
    assert holder.catalog_fingerprint(lambda:{'fingerprint':'x'})==('x',('stable',))
    assert holder.catalog_observation is None


def test_real_metadata_mutation_changes_fingerprint_and_aba_cannot_reuse_stale_plan(monkeypatch):
    import copy
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import regime
    item=copy.deepcopy(INDICATOR_REGISTRY.resolve('ema','1.0.0').definition.default_instance())
    item['id']='ema';item['parameters']['length']=5;item['outputs']={'value':'ema'}
    cfg={'version':'indicator_pack.v3','computations':[item]}
    with cache.computation_plan_scope():
        first=cache.compile_runtime_computation_plan(cfg)
        holder=cache._active_cache.get();first_revision=holder.catalog_observation[2]
        with monkeypatch.context() as changed:
            changed.setitem(regime.NUMERIC_POLICY_DEFINITION,'diagnostic_revision',123)
            second=cache.compile_runtime_computation_plan(cfg)
            assert second is not first
            assert second.catalog_fingerprint!=first.catalog_fingerprint
            assert holder.catalog_observation[2] is not first_revision
        third=cache.compile_runtime_computation_plan(cfg)
        assert third is not first and third.catalog_fingerprint==first.catalog_fingerprint
        assert holder.catalog_observation[2] is not first_revision


def test_revision_object_is_included_in_observation_admission_bound(monkeypatch):
    token=('stable',);fingerprint='same'
    monkeypatch.setattr(cache,'runtime_catalog_token',lambda:token)
    old_size,_=cache._entry_size((token,),fingerprint)
    new_size,_=cache._entry_size((token,object()),fingerprint)
    assert new_size > old_size
    monkeypatch.setattr(cache,'_MAX_KEY_BYTES',old_size)
    holder=cache._PlanCache()
    assert holder.catalog_fingerprint(lambda:{'fingerprint':fingerprint})==(fingerprint,token)
    assert holder.catalog_observation is None


def test_native_wrappers_reused_without_reusing_dynamic_catalog_snapshot():
    from ati_shared_sdk.common.workflow_runtime import runtime_catalog_cache as token_module
    one=token_module.runtime_catalog_token();two=token_module.runtime_catalog_token()
    assert one==two and one is not two
    for left,right in zip(one[2],two[2]):
        assert left[1] is right[1] and left[3] is right[3]
        assert all(a is b for a,b in zip(left[2],right[2]))
