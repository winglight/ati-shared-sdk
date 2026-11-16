"""Conservative native-catalog input token; no cross-call or cross-run cache.

The caller keeps at most one token/fingerprint in its attempt-owned bounded cache,
checks token stability around catalogue reads, and falls back when this returns None.
"""
from __future__ import annotations

import json
from types import FunctionType
from ati_shared_sdk.common.strategy_semantics import indicator_kernels as kernels_module
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import registry as registry_module
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import (
    IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition,
    IndicatorKernel,
)
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.factory import CallableIndicatorKernel
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.regime import RegimeIndicatorKernel
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.pine_atr import PineAtrKernel
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.obv import ObvKernel
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.causal_components import CausalComponentKernel
from ati_shared_sdk.common.workflow_runtime import feature_config_registry as catalog_module
from ati_shared_sdk.common.history_requirements import HistoryRequirement

_NATIVE_GETTER = catalog_module.get_computation_catalog
_HOOKS = tuple((cls, name, getattr(cls, name)) for cls, names in (
    (catalog_module, ('get_execution_computation_catalog',)),
    (registry_module.IndicatorRegistry, ('catalog', 'definitions', 'resolve', '_default_instance')),
    (IndicatorDefinition, ('as_catalog_item', 'default_instance')),
    (InputPortDefinition, ('as_dict',)), (OutputPortDefinition, ('as_dict',)),
    (ParameterDefinition, ('as_dict','has_default')),
    (IndicatorKernel, ('catalog_metadata','required_history')),
    (CallableIndicatorKernel, ('catalog_metadata','required_history','validate_configuration','compute')),
    (RegimeIndicatorKernel, ('catalog_metadata','required_history','validate_configuration','compute')),
    (PineAtrKernel, ('catalog_metadata','required_history','validate_configuration','compute')),
    (ObvKernel, ('catalog_metadata','required_history','validate_configuration','compute')),
    (CausalComponentKernel, ('catalog_metadata','required_history','validate_configuration','compute','_parameters','_pure')),
    (HistoryRequirement, ('as_dict',)),
) for name in names)
_NATIVE_KERNELS = tuple(kernels_module.INDICATOR_REGISTRY._items.values())
_NATIVE_DEFINITIONS = tuple(kernel.definition for kernel in _NATIVE_KERNELS)
# Keep the tuples above alive: IDs cannot be reused while their native objects
# remain strongly referenced. Membership stays identity-only, never extension equality.
_NATIVE_KERNEL_IDS = frozenset(map(id, _NATIVE_KERNELS))
_NATIVE_DEFINITION_IDS = frozenset(map(id, _NATIVE_DEFINITIONS))
_NATIVE_CALLBACKS = {id(kernel): (kernel._compute, kernel._validate, kernel._required_history)
                     for kernel in _NATIVE_KERNELS if type(kernel) is CallableIndicatorKernel}
_NATIVE_COMPONENT_STATE = {
    id(kernel): tuple(getattr(kernel, field) for field in ('_module', '_scan', '_events', '_outputs'))
    for kernel in _NATIVE_KERNELS if type(kernel) is CausalComponentKernel
}
_MAX_CHARS = 128 * 1024

class _Identity:
    """A strong reference avoids id reuse without invoking extension equality."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __hash__(self):
        return id(self.value)

    def __eq__(self, other):
        return type(other) is _Identity and self.value is other.value


# The native objects already have process-lifetime strong references above.
# Reuse their identity-only wrappers, not any mutable catalog observations.
_NATIVE_IDENTITIES = {id(value): _Identity(value)
    for value in (*_NATIVE_KERNELS, *_NATIVE_DEFINITIONS,
                  *(value for callbacks in _NATIVE_CALLBACKS.values() for value in callbacks))}


class _Unsupported(ValueError):
    pass


class _Snapshot:
    def snapshot(self, value):
        # This is internal metadata from the original audited native catalogue,
        # not caller configuration. Observe exactly its existing JSON semantics
        # in the C encoder instead of duplicating the large schema walk in Python.
        # The limit bounds RETAINED tokens; temporary serialization has the same
        # trust boundary as get_computation_catalog, not a new preallocation cap.
        result = json.dumps(value, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=True, allow_nan=False)
        if len(result) > _MAX_CHARS:
            raise _Unsupported()
        return result


def runtime_catalog_token() -> tuple | None:
    """None preserves ordinary dynamic-catalog reads, not a swallowed error.

    The native catalogue is a projection of immutable definition records plus
    mutable parameter defaults/enums and dynamic history/metadata. Snapshot only
    those inputs, without constructing verbose designer metadata. Extensions or
    changed definition objects keep the original full-fingerprint path.
    """
    try:
        if catalog_module.get_computation_catalog is not _NATIVE_GETTER:
            return None
        if any(getattr(cls, name) is not original for cls, name, original in _HOOKS):
            return None
        registry = kernels_module.INDICATOR_REGISTRY
        if (type(registry) is not registry_module.IndicatorRegistry
                or set(vars(registry)) != {"_items"}
                or type(registry._items) is not dict):
            return None
        snapshot = _Snapshot()
        entries = []
        dynamic = []
        metadata = {}
        items = tuple(registry._items.items())
        if any(type(key) is not tuple or len(key) != 2
               or any(type(part) is not str for part in key) for key, _ in items):
            return None
        for key, kernel in sorted(items):
            kind = type(kernel)
            if id(kernel) not in _NATIVE_KERNEL_IDS:
                return None
            if kind is CallableIndicatorKernel:
                if set(vars(kernel)) != {"definition", "_compute", "_validate", "_required_history"}:
                    return None
                functions = (kernel._compute, kernel._validate, kernel._required_history)
                if any(fn is not None and type(fn) is not FunctionType for fn in functions):
                    return None
                native = _NATIVE_CALLBACKS[id(kernel)]
                if any(actual is not original for actual, original in zip(functions, native)):
                    return None
            elif kind is RegimeIndicatorKernel:
                if set(vars(kernel)) != {"definition"}:
                    return None
                functions = ()
            elif kind in (PineAtrKernel, ObvKernel):
                if vars(kernel):
                    return None
                functions = ()
            elif kind is CausalComponentKernel:
                if set(vars(kernel)) != {'definition', '_module', '_scan', '_events', '_outputs'}:
                    return None
                actual = tuple(getattr(kernel, field) for field in ('_module', '_scan', '_events', '_outputs'))
                if any(value is not original for value, original in zip(actual, _NATIVE_COMPONENT_STATE[id(kernel)])):
                    return None
                functions = ()
            else:
                return None
            definition = kernel.definition
            if (type(definition) is not IndicatorDefinition
                    or id(definition) not in _NATIVE_DEFINITION_IDS):
                return None
            # Native frozen definitions/port records are immutable; their Any
            # parameter defaults/enums can legally mutate and must be inspected.
            defaults = {p.name: p.default for p in definition.parameters if p.has_default}
            history = kernel.required_history(defaults)
            if type(history) is not HistoryRequirement:
                return None
            # Audited native implementations depend on class/module metadata,
            # not the instance definition. Observe that shared projection once
            # per token, while still inspecting every mutable default/history.
            # The hook and exact-type checks above reject custom implementations.
            # Component metadata includes its own module's mutable grouping
            # contract; observing one component cannot bless the other modules.
            metadata_key = f'{kind.__name__}:{key!r}' if kind is CausalComponentKernel else kind.__name__
            if metadata_key not in metadata:
                metadata[metadata_key] = kernel.catalog_metadata()
            dynamic.append((
                tuple((p.has_default, p.default if p.has_default else None, p.enum)
                      for p in definition.parameters),
                history.as_dict(config_dependent=True),
                metadata_key,
            ))
            entries.append((key, _NATIVE_IDENTITIES[id(kernel)],
                            tuple(_NATIVE_IDENTITIES[id(fn)] for fn in functions), _NATIVE_IDENTITIES[id(definition)]))
        return (_Identity(registry), snapshot.snapshot((
            catalog_module.FORMULA_COMPUTATION_LANGUAGE_VERSION, dynamic, metadata,
        )), tuple(entries))
    except (ValueError, TypeError, AttributeError, RuntimeError, OverflowError, RecursionError):
        # The ordinary compiler remains responsible for precise validation/error
        # ordering; unsuccessful observations never become reusable fingerprints.
        return None
