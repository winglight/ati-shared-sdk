"""Actual ETH input scope. This is not an exchange-session certificate.

The caller binds source selection to its native owner. Runtime still validates
actual bytes and causal context availability independently of this scope guard.
"""
from collections.abc import Mapping
from copy import deepcopy
from bisect import bisect_right
import re
from .observed_coverage import instant
from ati_shared_sdk.common.canonical_json import canonical_hash

VERSION = 'research-source-input-session.v2'


def build(snapshot, policy, rows):
    sources=[]
    windows=snapshot.get('contextSourceWindows') or {}
    for row in rows:
        role=row.get('coverageRole','PRIMARY')
        source=dict(datasetKey=row['datasetKey'],symbol=row['symbol'],timeframe=row['timeframe'],
            coverageRole=role,mode='ACTUAL_WINDOW',window=deepcopy(row['window']))
        if role=='HIGHER_CONTEXT':
            bounds=windows.get(row['datasetKey']) or (row.get('contextProof') or {}).get('readWindow')
            if not isinstance(bounds,Mapping):
                raise ValueError('input_scope_invalid: explicit context source window required')
            source['sourceWindow']=deepcopy(bounds)
        if policy['session']=='RTH' and role!='HIGHER_CONTEXT':
            intervals=snapshot.get('inputSessionIntervals')
            if not isinstance(intervals,Mapping) or row['datasetKey'] not in intervals:
                raise ValueError('input_scope_invalid: explicit RTH intervals required')
            source.update(mode='EXPLICIT_INTERVALS',intervals=deepcopy(intervals[row['datasetKey']]))
        sources.append(source)
    body=dict(schemaVersion=VERSION,policy=deepcopy(policy),datasets=sources)
    contract={**body,'contentHash':canonical_hash(body)}
    validate(contract)
    return contract


def validate(contract):
    from .input_sessions import validate_input_session_policy
    if (not isinstance(contract,dict) or set(contract)!={'schemaVersion','policy','datasets','contentHash'}
            or contract['schemaVersion']!=VERSION
            or contract['contentHash']!=canonical_hash({k:v for k,v in contract.items() if k!='contentHash'})
            or validate_input_session_policy(contract['policy'])['session'] not in {'ETH','RTH'}):
        raise ValueError('input_scope_invalid: contract hash, policy or version')
    rows=contract['datasets']
    if not isinstance(rows,list) or not rows:
        raise ValueError('input_scope_invalid: missing dataset scope')
    result={}
    for row in rows:
        if not isinstance(row,Mapping):raise ValueError('input_scope_invalid: dataset')
        allowed={'datasetKey','symbol','timeframe','coverageRole','mode','window','sourceWindow','intervals'}
        key=row.get('datasetKey'); role=row.get('coverageRole')
        if (set(row)-allowed or not row.get('symbol') or not row.get('timeframe')
                or key!=f"{row['symbol']}|{row['timeframe']}" or key in result
                or row.get('mode') not in {'ACTUAL_WINDOW','EXPLICIT_INTERVALS'} or role not in {'PRIMARY','HIGHER_CONTEXT','LOWER_DISTRIBUTION'}):
            raise ValueError('input_scope_invalid: ambiguous dataset or role')
        window=row.get('window')
        if not isinstance(window,Mapping) or set(window)!={'startTime','endTime'}:
            raise ValueError('input_scope_invalid: logical window')
        lo,hi=instant(window['startTime']),instant(window['endTime'])
        source=row.get('sourceWindow',window)
        if not isinstance(source,Mapping) or set(source)!={'startTime','endTime'}:
            raise ValueError('input_scope_invalid: source window')
        lower,upper=instant(source['startTime']),instant(source['endTime'])
        if not lo<hi or not lower<upper or upper>hi or (role!='HIGHER_CONTEXT' and source!=window):
            raise ValueError('input_scope_invalid: actual read window')
        if role=='HIGHER_CONTEXT' and 'sourceWindow' not in row:
            raise ValueError('input_scope_invalid: context window required')
        explicit=contract['policy']['session']=='RTH' and role!='HIGHER_CONTEXT'
        if (row['mode']=='EXPLICIT_INTERVALS') != explicit:
            raise ValueError('input_scope_invalid: input policy mode changed')
        intervals=[]
        if explicit:
            raw=row.get('intervals')
            if not isinstance(raw,list):raise ValueError('input_scope_invalid: explicit intervals required')
            previous=None
            for part in raw:
                if not isinstance(part,Mapping) or set(part)!={'startTime','endTime'}:
                    raise ValueError('input_scope_invalid: explicit interval shape')
                a,b=instant(part['startTime']),instant(part['endTime'])
                if not lower<=a<b<=upper or previous is not None and a<previous:
                    raise ValueError('input_scope_invalid: explicit interval bounds or ordering')
                intervals.append((a,b));previous=b
        elif 'intervals' in row:
            raise ValueError('input_scope_invalid: unrequested input intervals')
        result[key]={'row':dict(row),'lower':lower,'upper':upper,'intervals':intervals}
    return result


def bind(contract, manifest):
    sources=validate(contract)
    from .references import _validate_manifest_read_semantics
    from .read_semantics import BAR_READ_SEMANTICS_VERSION
    _validate_manifest_read_semantics(manifest,required_version=BAR_READ_SEMANTICS_VERSION)
    keys=set(sources)
    if (not isinstance(manifest,Mapping) or set(manifest.get('datasetStartTimes') or {})!=keys
            or set(manifest.get('datasetEndTimes') or {})!=keys
            or {f'{s}|{t}' for s,t in manifest.get('datasets',[])}!=keys
            or len(manifest.get('datasets',[]))!=len(keys)):
        raise ValueError('input_scope_invalid: prepared dataset scope')
    qlo,qhi=instant(manifest.get('startTime')),instant(manifest.get('endTime'))
    if not min(s['lower'] for s in sources.values())<=qlo<qhi<=max(s['upper'] for s in sources.values()):
        raise ValueError('input_scope_invalid: prepared query scope')
    refs=manifest.get('references')
    if not isinstance(refs,list) or {r.get('datasetKey') for r in refs if isinstance(r,Mapping)}!=keys:
        raise ValueError('input_scope_invalid: prepared physical references')
    for key,source in sources.items():
        lo,hi=instant(manifest['datasetStartTimes'][key]),instant(manifest['datasetEndTimes'][key])
        if not source['lower']<=lo<hi<=source['upper'] or not qlo<=lo<hi<=qhi:
            raise ValueError('input_scope_invalid: prepared history outside source window')
        exclusive=(manifest.get('datasetEndExclusive') or {}).get(key,manifest.get('endExclusive',False))
        if type(exclusive) is not bool:raise ValueError('input_scope_invalid: endpoint convention')
        previous=None
        for ref in sorted((r for r in refs if r['datasetKey']==key),key=lambda r:instant(r['metadata']['chunkStartTime'])):
            meta=ref.get('metadata') or {}; first,last=instant(meta.get('chunkStartTime')),instant(meta.get('chunkEndTime'))
            count=ref.get('rowCount');checksum=ref.get('checksum')
            if (not lo<=first<=last<source['upper'] or (last>=hi if exclusive else last>hi)
                    or previous is not None and first<=previous
                    or type(count) is not int or count<=0 or first==last and count!=1
                    or not isinstance(checksum,str) or not re.fullmatch('[0-9a-f]{64}',checksum)
                    or ref.get('redisKey')!='cloud:studio-md:query:payload:'+checksum):
                raise ValueError('input_scope_invalid: prepared physical chunk')
            previous=last
    return {**manifest,'inputSessionContractHash':contract['contentHash']}


def filter_bars(contract, manifest, bars, *, symbol, timeframe):
    if manifest.get('inputSessionContractHash')!=contract['contentHash']:
        raise ValueError('input_scope_invalid: prepared contract changed')
    bind(contract,manifest)
    key=f'{symbol.strip().upper()}|{timeframe.strip().lower()}'
    source=validate(contract).get(key)
    if source is None:raise ValueError('input_scope_invalid: undeclared source')
    lo,hi=instant(manifest['datasetStartTimes'][key]),instant(manifest['datasetEndTimes'][key])
    exclusive=(manifest.get('datasetEndExclusive') or {}).get(key,manifest.get('endExclusive',False))
    chunks=sorted((instant(r['metadata']['chunkStartTime']),instant(r['metadata']['chunkEndTime'])) for r in manifest['references'] if r['datasetKey']==key)
    starts=[a for a,b in chunks]
    interval_starts=[a for a,b in source['intervals']]
    previous=None
    selected=[]
    for row in bars:
        stamp=instant(row.get('timestamp') or row.get('time'))
        if (stamp<lo or (stamp>=hi if exclusive else stamp>hi)
                or previous is not None and stamp<=previous):
            raise ValueError('input_scope_invalid: actual label outside scope or unordered')
        chunk=bisect_right(starts,stamp)-1
        if chunk<0 or stamp>chunks[chunk][1]:raise ValueError('input_scope_invalid: label outside physical references')
        previous=stamp
        interval=None
        if source['row']['mode']=='EXPLICIT_INTERVALS':
            index=bisect_right(interval_starts,stamp)-1
            if index<0 or stamp>=source['intervals'][index][1]:continue
            interval=source['intervals'][index]
        # Nonselected RTH rows never reach features. Their physical origin and
        # order are checked above, not promoted into a new completion gate.
        if any(row.get(k) is False for k in ('is_closed','isClosed','closed')):
            raise ValueError('input_scope_invalid: unfinished actual bar')
        clocks=[instant(row[field]) for field in ('end','aggregationBoundary') if row.get(field) is not None]
        if any(not stamp<closed<=source['upper'] for closed in clocks):
            raise ValueError('input_scope_invalid: actual completion outside source window')
        if interval is not None:
            if not clocks:
                raise ValueError('input_scope_invalid: actual RTH completion clock required')
            if max(clocks)>interval[1]:
                raise ValueError('input_scope_invalid: actual bar crosses explicit session close')
        selected.append(row)
    return selected
