"""Isolated EE candidates without recursively copying scalar history records."""
from __future__ import annotations

from ati_shared_sdk.common.ee_engine import EEContext
from ati_shared_sdk.common.exit_protection import MainProtectionState, ProtectionBar

_SCALAR_TYPES = (str, int, float, bool, type(None))


def clone_ee_context(context: EEContext) -> EEContext:
    """Keep the deepcopy ownership contract, including distinct historical bars.

    ProtectionBar currently contains only scalar fields. Its shallow model copy
    is therefore a full independent copy, not shared mutable history. Seed the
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
    for state in context.protection_states.values():
        if type(state) is not MainProtectionState or type(getattr(state, 'bars', None)) is not list:
            continue
        for bar in state.bars:
            if (id(bar) not in memo
                    and type(bar) is ProtectionBar
                    and type(bar.__dict__) is dict
                    and type(getattr(bar, '__pydantic_fields_set__', None)) is set
                    and all(type(name) is str for name in bar.__pydantic_fields_set__)
                    and getattr(bar, '__pydantic_private__', False) is None
                    and getattr(bar, '__pydantic_extra__', False) is None
                    and all(type(value) in _SCALAR_TYPES for value in bar.__dict__.values())):
                copied = bar.model_copy(deep=False)
                # Preserve aliases to a model's containers as deepcopy would.
                key = id(bar.__dict__)
                if key in memo:
                    object.__setattr__(copied, '__dict__', memo[key])
                else:
                    memo[key] = copied.__dict__
                # Pydantic deliberately copies fields_set outside its memo;
                # retain that metadata behavior rather than introducing aliases.
                memo[id(bar)] = copied
    return context.__deepcopy__(memo) if memo else context.model_copy(deep=True)
