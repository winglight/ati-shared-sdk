"""Native catalogue tokens preserve mutable metadata and extension fallbacks."""
import copy
from dataclasses import replace

import pytest

from ati_shared_sdk.common.strategy_semantics import indicator_kernels as kernels
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import regime
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.factory import CallableIndicatorKernel
from ati_shared_sdk.common.workflow_runtime import feature_config_registry
from ati_shared_sdk.common.workflow_runtime import runtime_catalog_cache as subject


def test_native_token_stable_hashable_and_no_source_mutation():
    before = copy.deepcopy(feature_config_registry.get_computation_catalog())
    one = subject.runtime_catalog_token()
    assert one is not None
    assert one == subject.runtime_catalog_token()
    assert hash(one) == hash(subject.runtime_catalog_token())
    assert feature_config_registry.get_computation_catalog() == before


def test_native_getter_replacement_falls_back_even_same_output(monkeypatch):
    original = feature_config_registry.get_computation_catalog
    monkeypatch.setattr(feature_config_registry, 'get_computation_catalog', lambda: original())
    assert subject.runtime_catalog_token() is None


def test_unknown_registry_and_kernel_fall_back(monkeypatch):
    registry = kernels.IndicatorRegistry()
    monkeypatch.setattr(kernels, 'INDICATOR_REGISTRY', registry)
    assert subject.runtime_catalog_token() is not None  # Empty native registry is deterministic.
    known = subject._NATIVE_KERNELS[0]
    unknown = CallableIndicatorKernel(known.definition, known._compute)
    registry.register(unknown)
    assert subject.runtime_catalog_token() is None


def test_new_frozen_definition_and_callback_replacement_fall_back(monkeypatch):
    kernel = kernels.INDICATOR_REGISTRY.resolve('ema', '1.0.0')
    with monkeypatch.context() as changed:
        changed.setattr(kernel, 'definition', replace(kernel.definition, title='Changed'))
        assert subject.runtime_catalog_token() is None
    with monkeypatch.context() as changed:
        changed.setattr(kernel, '_required_history', lambda parameters: 3)
        assert subject.runtime_catalog_token() is None
    assert subject.runtime_catalog_token() is not None


def test_mutable_default_dict_and_list_change_token_and_restore():
    entries = [p for kernel in subject._NATIVE_KERNELS for p in kernel.definition.parameters]
    for kind in (dict, list):
        value = next(p.default for p in entries if p.has_default and type(p.default) is kind)
        saved = copy.deepcopy(value)
        before = subject.runtime_catalog_token()
        try:
            if kind is dict:
                value['diagnostic_revision'] = 2
            else:
                value.append(123)
            after = subject.runtime_catalog_token()
            assert after is None or after != before
        finally:
            value.clear()
            value.update(saved) if kind is dict else value.extend(saved)
        assert subject.runtime_catalog_token() == before


def test_catalogue_metadata_global_changes_are_observed(monkeypatch):
    before = subject.runtime_catalog_token()
    monkeypatch.setitem(regime.NUMERIC_POLICY_DEFINITION, 'diagnostic_revision', 7)
    after = subject.runtime_catalog_token()
    assert after is not None and after != before


def test_required_history_implementation_changes_fall_back(monkeypatch):
    before = subject.runtime_catalog_token()
    original = CallableIndicatorKernel.required_history
    monkeypatch.setattr(CallableIndicatorKernel, 'required_history', lambda self, params: original(self, params))
    assert before is not None and subject.runtime_catalog_token() is None


def test_language_and_registry_contents_change_token(monkeypatch):
    before = subject.runtime_catalog_token()
    with monkeypatch.context() as changed:
        changed.setattr(feature_config_registry, 'FORMULA_COMPUTATION_LANGUAGE_VERSION', 'future')
        assert subject.runtime_catalog_token() != before
    key, kernel = next(iter(kernels.INDICATOR_REGISTRY._items.items()))
    with monkeypatch.context() as changed:
        changed.delitem(kernels.INDICATOR_REGISTRY._items, key)
        assert subject.runtime_catalog_token() != before
    assert subject.runtime_catalog_token() == before


def test_retained_token_byte_limit_falls_back(monkeypatch):
    monkeypatch.setattr(subject, '_MAX_CHARS', 1)
    assert subject.runtime_catalog_token() is None


def test_cyclic_or_non_json_mutable_default_falls_back():
    value = next(p.default for kernel in subject._NATIVE_KERNELS for p in kernel.definition.parameters
                 if p.has_default and type(p.default) is dict)
    saved = copy.deepcopy(value)
    try:
        value['cycle'] = value
        assert subject.runtime_catalog_token() is None
        value.pop('cycle')
        value['extension'] = object()
        assert subject.runtime_catalog_token() is None
    finally:
        value.clear()
        value.update(saved)


def test_plain_oversized_internal_metadata_is_not_retained():
    with pytest.raises(subject._Unsupported):
        subject._Snapshot().snapshot({"internal": "x" * (subject._MAX_CHARS + 1)})


@pytest.mark.parametrize('name', ['pine_atr', 'obv', 'period_extrema'])
def test_new_native_kernel_implementations_and_instance_overrides_still_fall_back(monkeypatch, name):
    kernel = next(k for k in subject._NATIVE_KERNELS if k.definition.name == name)
    assert subject.runtime_catalog_token() is not None
    with monkeypatch.context() as changed:
        original = type(kernel).catalog_metadata
        changed.setattr(type(kernel), 'catalog_metadata', lambda self: original(self))
        assert subject.runtime_catalog_token() is None
    with monkeypatch.context() as changed:
        changed.setitem(vars(kernel), 'compute', lambda *args: {})
        assert subject.runtime_catalog_token() is None
    assert subject.runtime_catalog_token() is not None


def test_each_component_module_metadata_is_observed_and_callback_replacement_is_rejected(monkeypatch):
    kernel = next(k for k in subject._NATIVE_KERNELS
                  if k.definition.name == 'period_extrema' and hasattr(k._module, 'GROUPING_CONTRACT'))
    before = subject.runtime_catalog_token()
    catalog = feature_config_registry.get_computation_catalog()['fingerprint']
    with monkeypatch.context() as changed:
        changed.setitem(kernel._module.GROUPING_CONTRACT, 'diagnostic_revision', 7)
        assert subject.runtime_catalog_token() not in (None, before)
        assert feature_config_registry.get_computation_catalog()['fingerprint'] != catalog
    with monkeypatch.context() as changed:
        changed.setattr(kernel, '_scan', lambda *args: ([], {}))
        assert subject.runtime_catalog_token() is None
    assert subject.runtime_catalog_token() == before



def test_native_membership_does_not_rescan_identity_tuples(monkeypatch):
    """Per-bar token cost must remain linear in catalogue size, not quadratic."""
    class CountedTuple(tuple):
        iterations = 0
        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    before = subject.runtime_catalog_token()
    kernels = CountedTuple(subject._NATIVE_KERNELS)
    definitions = CountedTuple(subject._NATIVE_DEFINITIONS)
    monkeypatch.setattr(subject, '_NATIVE_KERNELS', kernels)
    monkeypatch.setattr(subject, '_NATIVE_DEFINITIONS', definitions)
    assert subject.runtime_catalog_token() == before
    assert kernels.iterations == definitions.iterations == 0
    assert subject._NATIVE_KERNEL_IDS == frozenset(map(id, kernels))
    assert subject._NATIVE_DEFINITION_IDS == frozenset(map(id, definitions))
