"""Independent copies of native replay containers, preserving deepcopy semantics."""
import copy


def _copy_runtime_containers(value, memo=None):
    """Deepcopy ordinary frames without dispatching for every scalar cell.

    Preserve cycles/aliases and delegate custom containers and values to their
    original deepcopy protocol. No mutable frame/checkpoint data is shared.
    """
    scalar_types = (str, int, float, bool, type(None))
    if type(value) in scalar_types:
        return value
    memo = {} if memo is None else memo
    if id(value) in memo:
        return memo[id(value)]
    if type(value) is dict and all(type(key) in scalar_types for key in value):
        result = value.copy()
        memo[id(value)] = result
        for key, item in value.items():
            if type(item) not in scalar_types:
                result[key] = _copy_runtime_containers(item, memo)
        return result
    if type(value) is list:
        result = value.copy()
        memo[id(value)] = result
        for index, item in enumerate(value):
            if type(item) not in scalar_types:
                result[index] = _copy_runtime_containers(item, memo)
        return result
    return copy.deepcopy(value, memo)

