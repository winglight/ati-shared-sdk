"""Integrity checks for server-pinned daily clock receipts on the existing reader.

These checks do not create authority: receipts originate from the authenticated
query service and its pinned source registry, never from an execution request.
Full daily OHLCV/proof inspection is offline integrity, not an open-time feature.
"""
from __future__ import annotations
import json
import re
from collections.abc import Mapping
from .daily_execution_clock import digest, validate_daily_proof, _calendar, _stamp

from .read_semantics import DAILY_CLOCK_PROJECTION_VERSION, DAILY_CLOCK_FIELDS


def _object(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ValueError('daily_clock_object_required')
    return dict(value)


def validate_owner_receipt(value, *, owner_ref=None, source_version_id=None, instrument_id=None,
                           start=None, end=None):
    r = _object(value)
    fields = {'schemaVersion','dailyClockOwnerRef','ownerHash','sourceVersionId','instrumentId','startTime','endTime',
              'calendarHash','calendar','authorizedChain','normalizedMinuteManifestHash','provenanceLevel'}
    if (set(r) != fields or r['schemaVersion'] != 'daily-clock-owner.v1'
            or r['provenanceLevel'] != 'server_pinned_normalized_minutes'
            or not isinstance(r['instrumentId'], str) or not r['instrumentId'].startswith('future.')):
        raise ValueError('daily_clock_owner_receipt_invalid')
    for k in ('ownerHash','calendarHash','normalizedMinuteManifestHash'):
        if not isinstance(r[k], str) or not re.fullmatch('[0-9a-f]{64}',r[k]):
            raise ValueError('daily_clock_owner_hash_invalid')
    for actual, expected in ((r['dailyClockOwnerRef'],owner_ref),(r['sourceVersionId'],source_version_id),(r['instrumentId'],instrument_id)):
        if expected is not None and actual != expected:
            raise ValueError('daily_clock_owner_identity_mismatch')
    if not _stamp(r['startTime']) < _stamp(r['endTime']):
        raise ValueError('daily_clock_owner_window_invalid')
    if start is not None and not _stamp(r['startTime']) <= _stamp(start) < _stamp(end) <= _stamp(r['endTime']):
        raise ValueError('daily_clock_owner_window_mismatch')
    _calendar(r['calendar'],r['calendarHash'],set())
    if r['calendar']['instrumentId'] != r['instrumentId']:
        raise ValueError('daily_clock_owner_calendar_product_mismatch')
    chain=r['authorizedChain']
    if not isinstance(chain,list) or not chain:
        raise ValueError('daily_clock_owner_chain_invalid')
    previous=None
    for seg in chain:
        if (not isinstance(seg,dict) or set(seg) != {'startTime','endTime','sourceContract'}
                or not isinstance(seg['sourceContract'],str) or not seg['sourceContract']
                or not _stamp(seg['startTime']) < _stamp(seg['endTime'])
                or (previous is not None and previous != _stamp(seg['startTime']))):
            raise ValueError('daily_clock_owner_chain_invalid')
        previous=_stamp(seg['endTime'])
    if _stamp(chain[0]['startTime']) > _stamp(r['startTime']) or previous < _stamp(r['endTime']):
        raise ValueError('daily_clock_owner_chain_scope_mismatch')
    return r


def manifest_owner(manifest, *, symbol, timeframe, start=None,end=None,owner_ref=None):
    value=manifest.get('dailyClockOwnerReceipt')
    if value is None:
        if owner_ref is not None or manifest.get('dailyClockProjectionVersion') is not None:
            raise ValueError('daily_clock_owner_receipt_missing')
        return None
    key=f'{symbol.upper()}|{timeframe}'
    if (timeframe != '1d' or manifest.get('dailyClockProjectionVersion') != DAILY_CLOCK_PROJECTION_VERSION
            or manifest.get('sourceIdentityPinned') is not True or manifest.get('endExclusive') is not True
            or manifest.get('referencePreparationComplete') is not True
            or manifest.get('readSemanticsVersion') != 'market-bars-read.v2'
            or manifest.get('adjustmentView') != 'raw'
            or set(manifest.get('sourceDatasetVersions',{})) != {key}):
        raise ValueError('daily_clock_manifest_scope_invalid')
    for ref in manifest.get('references',[]):
        metadata=ref.get('metadata') or {}
        if (ref.get('datasetKey') != key or metadata.get('sourceIdentityPinned') is not True
                or metadata.get('sourceDatasetVersion') != manifest['sourceDatasetVersions'][key]
                or metadata.get('sourceManifestHash') != (manifest.get('sourceManifestHashes') or {}).get(key)):
            raise ValueError('daily_clock_reference_source_mismatch')
    profile=(manifest.get('datasetProfiles') or {}).get(key) or {}
    if not profile.get('sourceVersionId') or profile.get('instrumentId') != f'future.{symbol.upper()}':
        raise ValueError('daily_clock_registered_source_binding_missing')
    return validate_owner_receipt(value,owner_ref=owner_ref,source_version_id=profile['sourceVersionId'],
                                  instrument_id=profile['instrumentId'],start=start,end=end)


def validate_clock_row(row,owner, *, expected_days=None, owner_receipt_hash=None):
    """Validate offline completeness; retain original daily label, never shift it."""
    receipt=_object(row.get('dailyClockReceipt'));proof=_object(row.get('dailyClockProof'))
    if (set(receipt) != {'proof','binding','ownerHash','calendarHash','ownerReceiptHash'} or receipt['proof'] != proof
            or receipt['ownerHash'] != owner['ownerHash'] or receipt['calendarHash'] != owner['calendarHash']
            or receipt['ownerReceiptHash'] != (owner_receipt_hash if owner_receipt_hash is not None else digest(owner))):
        raise ValueError('daily_clock_row_receipt_mismatch')
    label=_stamp(row['timestamp'])
    if (proof.get('instrumentId') != owner['instrumentId'] or _stamp(proof['tradeDateLabel']) != label
            or not _stamp(owner['startTime']) <= label < _stamp(owner['endTime'])):
        raise ValueError('daily_clock_row_scope_mismatch')
    contracts=[seg['sourceContract'] for seg in owner['authorizedChain'] if _stamp(seg['startTime']) <= label < _stamp(seg['endTime'])]
    binding=receipt['binding']
    if (not isinstance(binding,dict) or set(binding) != {'expected_proof_hash','expected_source_minute_hash','expected_source_contract'}
            or len(contracts) != 1 or binding['expected_source_contract'] != contracts[0]):
        raise ValueError('daily_clock_row_contract_mismatch')
    validate_daily_proof(proof,daily_ohlcv=[row[k] for k in ('open','high','low','close','volume')],**binding)
    days = expected_days if expected_days is not None else _calendar(owner['calendar'],owner['calendarHash'],{proof['tradeDateLabel'][:10]})
    expected=days.get(proof['tradeDateLabel'][:10])
    if not expected or any(proof[k] != expected.get(k) for k in ('minuteCount','minuteTimesHash','firstMinuteTime','lastMinuteTime')):
        raise ValueError('daily_clock_row_calendar_mismatch')
    return {**row,'dailyClockProof':proof,'dailyClockReceipt':receipt}


def validate_clock_rows(rows,owner):
    # One calendar pass per bounded Arrow batch, not one full-calendar scan per row.
    dates={_stamp(row['timestamp']).date().isoformat() for row in rows}
    days=_calendar(owner['calendar'],owner['calendarHash'],dates)
    owner_hash=digest(owner)
    return [validate_clock_row(row,owner,expected_days=days,owner_receipt_hash=owner_hash) for row in rows]
