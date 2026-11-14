"""Retain already-evaluated ASOF context in the existing graph replay transaction.

Only a byte-equivalent carried primary prefix may reuse prior joined rows. Fresh
rows always execute the normal causal join against currently available context.
"""
from copy import deepcopy
import hashlib
import json
from collections.abc import Mapping


def join_with_replay_context(primary_rows, context_rows, *, config, required_primary_fields,
                             context_count, retained_rows, replay_states, node_id, join):
    if replay_states is None:
        return join(primary_rows, context_rows, config=config, required_primary_fields=required_primary_fields)
    if type(retained_rows) is not int or not 1 <= retained_rows <= len(primary_rows):
        raise ValueError('asof_replay_retention_metadata_invalid')
    fingerprint = hashlib.sha256(json.dumps(
        {'config':config, 'requiredPrimaryFields':sorted(required_primary_fields or ())},
        sort_keys=True, separators=(',',':'), default=str).encode()).hexdigest()
    old = replay_states.get(node_id)
    if old is not None:
        if (not isinstance(old, Mapping)
                or set(old) != {'schemaVersion','fingerprint','primaryRows','joinedRows'}
                or old['schemaVersion'] != 'asof_replay_context.v1'
                or old['fingerprint'] != fingerprint
                or not isinstance(old['primaryRows'], list)
                or not isinstance(old['joinedRows'], list)
                or len(old['primaryRows']) != len(old['joinedRows'])):
            raise ValueError('asof_replay_context_checkpoint_invalid')
    # Older compatible replay snapshots have no ASOF entry. Preserve their
    # original join path for the first evaluation; existing downstream context
    # equality guards still reject any unavailable/revised historical match.
    # Do not turn a missing new transport cache into a new admission gate.
    reuse_count = context_count if old is not None else 0
    if reuse_count:
        if (context_count > len(old['primaryRows'])
                or primary_rows[:context_count] != old['primaryRows'][-context_count:]):
            raise ValueError('asof_replay_primary_context_mismatch')
        carried = deepcopy(old['joinedRows'][-context_count:])
        if any(not isinstance(a, Mapping) or any(a.get(k) != b.get(k) for k in ('timestamp','symbol','timeframe'))
               for a,b in zip(carried, primary_rows[:context_count])):
            raise ValueError('asof_replay_context_clock_mismatch')
    else:
        carried = []
    fresh = primary_rows[reuse_count:]
    joined = carried + (join(fresh, context_rows, config=config,
                            required_primary_fields=required_primary_fields) if fresh else [])
    if len(joined) != len(primary_rows):
        raise ValueError('asof_replay_primary_cardinality_changed')
    # Engine.run already stages this node-keyed bag and commits only on success.
    replay_states[node_id] = {'schemaVersion':'asof_replay_context.v1', 'fingerprint':fingerprint,
                             'primaryRows':deepcopy(primary_rows[-retained_rows:]),
                             'joinedRows':deepcopy(joined[-retained_rows:])}
    return joined
