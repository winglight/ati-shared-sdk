"""Isolated EE candidates without recursively copying scalar history records."""
from __future__ import annotations

from ati_shared_sdk.common.ee_engine import EEContext, EEPosition, EERiskState, EEStateMetrics
from ati_shared_sdk.common.exit_protection import MainProtectionState, ProtectionBar

_SCALAR_TYPES = (str, int, float, bool, type(None))
_SCALAR_MODELS = (ProtectionBar, EEPosition, EERiskState, EEStateMetrics)


def _seed_scalar_model(model, memo):
    if (id(model) not in memo and type(model) in _SCALAR_MODELS
            and type(model.__dict__) is dict
            and type(getattr(model, '__pydantic_fields_set__', None)) is set
            and all(type(name) is str for name in model.__pydantic_fields_set__)
            and getattr(model, '__pydantic_private__', False) is None
            and getattr(model, '__pydantic_extra__', False) is None
            and all(type(value) in _SCALAR_TYPES for value in model.__dict__.values())):
        copied = model.model_copy(deep=False)
        key = id(model.__dict__)
        if key in memo:
            object.__setattr__(copied, '__dict__', memo[key])
        else:
            memo[key] = copied.__dict__
        memo[id(model)] = copied


def clone_ee_context(context: EEContext) -> EEContext:
    """Keep the deepcopy ownership contract, including distinct historical bars.

    Core position/risk/metrics models and ProtectionBar have scalar fields.
    Their shallow model copies are full independent copies. Seed the
    deepcopy memo with those copies and let ordinary deepcopy handle all state,
    containers and aliases. Unknown subclasses, private state or future mutable
    fields retain the original conservative path.
    """
    if (type(context) is not EEContext
            or type(getattr(context, 'protection_states', None)) is not dict
            or getattr(context, '__pydantic_private__', False) is not None
            or getattr(context, '__pydantic_extra__', False) is not None):
        return context.model_copy(deep=True)
    memo = {}
    for model in (context.position, context.risk, context.state_metrics):
        _seed_scalar_model(model, memo)
    for state in context.protection_states.values():
        if type(state) is not MainProtectionState or type(getattr(state, 'bars', None)) is not list:
            continue
        for bar in state.bars:
            _seed_scalar_model(bar, memo)
    return context.__deepcopy__(memo) if memo else context.model_copy(deep=True)
