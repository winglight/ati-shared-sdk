"""Exact continuation of declared finite-window pure numeric kernels.

The original batch algorithm is reused; no statistic is reimplemented. Only
its bounded input suffix is persisted, scoped by the normal computation owner.
"""
from copy import deepcopy


def compute_finite_window(context, inputs, parameters, *, kernel, history, batch):
    state = context.replay_state
    if state is None:
        return batch(context, inputs, parameters)
    identity = {'kernel': kernel, 'version': '1.0.0', 'parameters': dict(parameters)}
    if state and (state.get('schema') != 'finite_window_kernel.v1' or state.get('identity') != identity):
        raise ValueError('finite_window_replay_identity_changed')
    tail = state.get('tail', [])
    count = state.get('count', 0)
    keep = max(0, history - 1)
    if (not isinstance(tail, list) or type(count) is not int or count < 0
            or len(tail) != min(count, keep)):
        raise ValueError('finite_window_replay_state_invalid')
    fresh = list(inputs['source'])
    joined = [*tail, *fresh]
    output = batch(context, {**inputs, 'source': joined}, parameters)
    result = {}
    for port, values in output.items():
        if len(values) != len(joined):
            raise ValueError('finite_window_replay_cardinality_changed')
        result[port] = list(values)[len(tail):]
    state.clear()
    state.update(schema='finite_window_kernel.v1', identity=deepcopy(identity),
                 tail=deepcopy(joined[-keep:] if keep else []), count=count + len(fresh))
    return result
