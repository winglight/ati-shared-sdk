"""Retain already-evaluated ASOF context in the existing graph replay transaction.

Only a byte-equivalent carried primary prefix may reuse prior joined rows. Fresh
rows always execute the normal causal join against currently available context.
"""
from copy import deepcopy
import hashlib
import json
from collections.abc import Mapping


def join_with_replay_context(primary_rows, context_rows, *, config, required_primary_fields,
                             context_count, retained_rows, replay_states, node_id, join,
                             retain_context=False):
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
                or set(old) not in ({'schemaVersion','fingerprint','primaryRows','joinedRows'},
                                   {'schemaVersion','fingerprint','primaryRows','joinedRows','contextRows'})
                or old['schemaVersion'] != 'asof_replay_context.v1'
                or old['fingerprint'] != fingerprint
                or not isinstance(old['primaryRows'], list)
                or not isinstance(old['joinedRows'], list)
                or len(old['primaryRows']) != len(old['joinedRows'])):
            raise ValueError('asof_replay_context_checkpoint_invalid')
    if retain_context:
        context_rows = _merge_context_frames((old or {}).get('contextRows'), context_rows, config)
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
    if retain_context:
        replay_states[node_id]['contextRows'] = _retain_context_frames(primary_rows, context_rows, config)
    return joined


def _merge_context_frames(saved, incoming, config):
    from ..strategy_semantics.feature_frame import parse_utc_timestamp
    fields=tuple(config.get('partitionBy') or ['symbol']);clock=config.get('rightTime') or 'end'
    if saved is None:return incoming
    if not isinstance(saved,list) or len(saved)!=len(incoming):raise ValueError('asof_context_frame_checkpoint_invalid')
    result=[]
    for old,new in zip(saved,incoming):
        rows={}
        for group in (old,new):
            seen=set()
            for row in group:
                key=(*[row.get(k) for k in fields],parse_utc_timestamp(row.get(clock),path=clock))
                if key in seen:raise ValueError('asof_duplicate_timestamp')
                seen.add(key)
                if key in rows and rows[key]!=row:raise ValueError('asof_context_revision_requires_replay')
                rows[key]=row
        result.append(sorted(rows.values(),key=lambda r:parse_utc_timestamp(r.get(clock),path=clock)))
    return result


def _retain_context_frames(primary, frames, config):
    """Keep last usable match plus all later candidates, including delayed ones.

    Raw HTF bars are still consumed in source order. Availability controls only
    ASOF selection; pending observations must never block newer usable rows.
    """
    from bisect import bisect_left,bisect_right
    from ..strategy_semantics.asof_join import _AvailabilityIndex
    from ..strategy_semantics.feature_frame import parse_utc_timestamp
    fields=tuple(config.get('partitionBy') or ['symbol']);right=config.get('rightTime') or 'end';left=config.get('leftTime') or 'end'
    # Explicit independent decision clocks can move backwards. Preserve all
    # evidence in that uncommon case rather than assuming a monotone clock.
    if any(r.get('decisionTime') is not None for r in primary):return deepcopy(frames)
    clocks={}
    for row in primary:clocks[tuple(row.get(k) for k in fields)]=parse_utc_timestamp(row.get(left),path=left)
    result=[]
    for frame in frames:
        groups={}
        for row in frame:groups.setdefault(tuple(row.get(k) for k in fields),[]).append(row)
        retained=[]
        for key,rows in groups.items():
            rows=sorted(rows,key=lambda r:parse_utc_timestamp(r.get(right),path=right))
            times=[parse_utc_timestamp(r.get(right),path=right) for r in rows]
            at=clocks.get(key)
            if at is None:retained.extend(rows);continue
            limit=(bisect_right(times,at) if config.get('allowExactMatches',True) else bisect_left(times,at))-1
            index=_AvailabilityIndex(rows,right).rightmost(limit,at)
            retained.extend(rows[max(index,0):])
        result.append(deepcopy(retained))
    return result
