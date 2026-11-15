"""Temporary stable external ordering for read-only OMS lifecycle replay.

Inputs are checked typed models and stored as validated JSON, never pickle.
Only redundant operation ordering is disk-backed; the actual OMS state retains
its existing complete order/idempotency history.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import sqlite3
from tempfile import TemporaryDirectory
from .historical_runtime.event_rows import _event_temp_root


@contextmanager
def ordered_oms_operations(intents, events, *, parse_timestamp):
    from .single_asset_oms import SingleAssetOmsEventV1
    from .schemas import OrderIntentV2
    from .schemas.unified_runtime import UnifiedRuntimeContractError
    model_types = (OrderIntentV2, SingleAssetOmsEventV1)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    with TemporaryDirectory(prefix='oms-replay-', dir=_event_temp_root()) as directory:
        connection = sqlite3.connect(directory + '/operations.sqlite')
        try:
            connection.execute('PRAGMA cache_size=-2048')
            connection.execute('PRAGMA temp_store=FILE')
            connection.execute('CREATE TABLE operations (clock INTEGER, kind INTEGER, ordinal INTEGER, payload BLOB, digest BLOB, PRIMARY KEY(clock,kind,ordinal)) WITHOUT ROWID')
            for kind, rows in enumerate((intents, events)):
                for ordinal, row in enumerate(rows):
                    if not isinstance(row, model_types[kind]):
                        label = "intent" if kind == 0 else "event"
                        raise UnifiedRuntimeContractError(f"OMS replay {label} operation is invalid")
                    delta = parse_timestamp(row.available_at) - epoch
                    clock = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
                    payload = row.model_dump_json().encode("utf-8")
                    connection.execute('INSERT INTO operations VALUES (?,?,?,?,?)',
                        (clock, kind, ordinal, payload, hashlib.sha256(payload).digest()))
            connection.commit()

            def ordered():
                cursor = connection.execute('SELECT kind,payload,digest FROM operations ORDER BY clock,kind,ordinal')
                try:
                    for kind, payload, digest in cursor:
                        if hashlib.sha256(payload).digest() != digest:
                            raise ValueError('oms_replay_operation_checksum_mismatch')
                        yield kind, model_types[kind].model_validate_json(payload)
                finally:
                    cursor.close()
            iterator = ordered()
            try:
                yield iterator
            finally:
                iterator.close()
        finally:
            connection.close()
