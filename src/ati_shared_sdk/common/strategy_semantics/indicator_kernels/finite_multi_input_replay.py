"""Bounded aligned input suffixes for exact finite-window native kernels.

Only explicitly admitted kernels use this adapter. It reuses their original
batch implementation, preserving every input series and calculation order.
"""
from copy import deepcopy


def compute_finite_multi_input(context, inputs, parameters, *, kernel, history, batch):
    state = context.replay_state
    if state is None:
        return batch(context, inputs, parameters)
    identity = {'kernel': kernel, 'version': '1.0.0', 'parameters': dict(parameters)}
    if state and (set(state) != {'schema', 'identity', 'tails', 'count'}
                  or state.get('schema') != 'finite_multi_input.v1' or state.get('identity') != identity):
        raise ValueError('finite_multi_replay_identity_changed')
    fresh = {key: list(values) for key, values in inputs.items()}
    sizes = {len(values) for values in fresh.values()}
    if not fresh or len(sizes) != 1:
        raise ValueError('finite_multi_replay_input_alignment_invalid')
    count = state.get('count', 0)
    keep = max(0, history - 1)
    tails = state.get('tails', {key: [] for key in fresh})
    if (type(count) is not int or count < 0 or not isinstance(tails, dict)
            or set(tails) != set(fresh)
            or any(not isinstance(v, list) or len(v) != min(count, keep) for v in tails.values())):
        raise ValueError('finite_multi_replay_state_invalid')
    joined = {key: [*tails[key], *values] for key, values in fresh.items()}
    output = batch(context, joined, parameters)
    prior_size = min(count, keep)
    new_size = sizes.pop()
    result = {}
    for port, values in output.items():
        if len(values) != prior_size + new_size:
            raise ValueError('finite_multi_replay_cardinality_changed')
        result[port] = list(values)[prior_size:]
    if new_size:
        state.clear()
        state.update(schema='finite_multi_input.v1', identity=deepcopy(identity), count=count + new_size,
                     tails={key: deepcopy(values[-keep:] if keep else []) for key, values in joined.items()})
    return result
