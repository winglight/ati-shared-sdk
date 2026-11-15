"""Run-owned disk storage for derived replay events, never market-data bars.

Only trusted objects produced by this process are pickled. The private directory
and SQLite connection are scoped to one execution attempt and removed on every
exit. Reads decode one row; timestamp lookups decode only the matching batch.
"""
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
import hashlib
import pickle
import sqlite3
import sys
import tempfile
import threading


_stores = ContextVar('simulation_derived_event_stores', default=None)


def _event_temp_root():
    # Linux workers mount /tmp as a 512 MiB tmpfs, charged to their memory
    # limit. /var/tmp belongs to the disk-backed container filesystem.
    return '/var/tmp' if sys.platform.startswith('linux') else tempfile.gettempdir()


def _decode(payload, checksum):
    if hashlib.sha256(payload).digest() != checksum:
        raise ValueError('derived_replay_event_checksum_mismatch')
    return pickle.loads(payload)


@contextmanager
def replay_event_scope():
    owned = []
    token = _stores.set(owned)
    try:
        yield
    finally:
        _stores.reset(token)
        for store in reversed(owned):
            store.close()


def _stamp(value):
    if value is None:
        return None
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)).isoformat()
    except (ValueError, TypeError):
        return str(value)


class ReplayEventRows(Sequence):
    """Complete derived events with bounded decoding and indexed clocks."""

    def __init__(self, timestamp_resolver=None):
        self._directory = tempfile.TemporaryDirectory(prefix='studio-derived-events-', dir=_event_temp_root())
        self.path = self._directory.name
        self._lock = threading.RLock()
        self._closed = False
        self._count = 0
        self._timestamp_resolver = timestamp_resolver or _stamp
        self._connection = sqlite3.connect(self.path + '/events.sqlite', check_same_thread=False)
        self._connection.execute('PRAGMA journal_mode=DELETE')
        self._connection.execute('PRAGMA synchronous=OFF')
        self._connection.execute('PRAGMA cache_size=-2048')
        self._connection.execute('CREATE TABLE rows (ordinal INTEGER PRIMARY KEY, stamp TEXT, payload BLOB NOT NULL, checksum BLOB NOT NULL, source_key TEXT)')
        self._connection.execute('CREATE INDEX rows_clock ON rows(stamp, ordinal)')
        self._connection.execute('CREATE INDEX rows_source ON rows(source_key, ordinal)')
        owned = _stores.get()
        if owned is not None:
            owned.append(self)

    def _check(self):
        if self._closed:
            raise RuntimeError('derived_replay_event_store_closed')

    def append(self, row):
        # Materialize overlays to native dictionaries at the storage boundary.
        if not isinstance(row, Mapping):
            raise TypeError('derived_replay_event_requires_mapping')
        payload = pickle.dumps(dict(row), protocol=pickle.HIGHEST_PROTOCOL)
        if len(payload) > 8 * 1024 * 1024:
            raise ValueError('derived_replay_event_row_too_large')
        stamp = self._timestamp_resolver(row.get('timestamp') or row.get('eventTime'))
        with self._lock:
            self._check()
            embedded = row.get('signal') if isinstance(row.get('signal'), Mapping) else {}
            source_key = row.get('sourceSignalKey') or embedded.get('sourceSignalKey')
            self._connection.execute('INSERT INTO rows VALUES (?, ?, ?, ?, ?)',
                (self._count, stamp, payload, hashlib.sha256(payload).digest(), source_key))
            self._count += 1

    def extend(self, rows):
        for row in rows:
            self.append(row)

    @contextmanager
    def atomic_write(self):
        """One disk-backed derived-evidence write transaction."""
        with self._lock:
            self._check()
            previous = self._count
            self._connection.execute('SAVEPOINT derived_event_append')
            try:
                yield
                self._connection.execute('RELEASE derived_event_append')
            except BaseException:
                self._connection.execute('ROLLBACK TO derived_event_append')
                self._connection.execute('RELEASE derived_event_append')
                self._count = previous
                raise

    def extend_atomic(self, rows):
        """Publish derived evidence only when every row has been stored."""
        with self.atomic_write():
            self.extend(rows)

    def clear(self):
        with self._lock:
            self._check()
            self._connection.execute('DELETE FROM rows')
            self._count = 0

    def __len__(self):
        return self._count

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        with self._lock:
            self._check()
            record = self._connection.execute('SELECT payload,checksum FROM rows WHERE ordinal=?', (index,)).fetchone()
        if record is None:
            raise ValueError('derived_replay_event_row_missing')
        return _decode(*record)

    def replace(self, index, row):
        payload = pickle.dumps(dict(row), protocol=pickle.HIGHEST_PROTOCOL)
        if len(payload) > 8 * 1024 * 1024:
            raise ValueError('derived_replay_event_row_too_large')
        stamp = self._timestamp_resolver(row.get('timestamp') or row.get('eventTime'))
        with self._lock:
            self._check()
            existing = self._connection.execute('SELECT stamp,payload,checksum FROM rows WHERE ordinal=?', (index,)).fetchone()
            if existing is None:
                raise IndexError(index)
            if (existing[0] != stamp or _decode(*existing[1:]).get('sourceSignalKey') != row.get('sourceSignalKey')):
                raise ValueError('derived_replay_event_identity_changed')
            changed = self._connection.execute('UPDATE rows SET stamp=?,payload=?,checksum=? WHERE ordinal=?',
                (stamp, payload, hashlib.sha256(payload).digest(), index)).rowcount
        if changed != 1:
            raise IndexError(index)

    def __iter__(self):
        with self._lock:
            self._check()
            expected = self._count
            cursor = self._connection.execute('SELECT ordinal,payload,checksum FROM rows WHERE ordinal<? ORDER BY ordinal', (expected,))
        consumed = 0
        try:
            while True:
                with self._lock:
                    self._check()
                    record = cursor.fetchone()
                if record is None:
                    break
                if record[0] != consumed:
                    raise ValueError('derived_replay_event_row_missing')
                consumed += 1
                yield _decode(*record[1:])
            if consumed != expected:
                raise ValueError('derived_replay_event_row_count_changed')
        finally:
            with self._lock:
                if not self._closed:
                    cursor.close()

    def __eq__(self, other):
        if not isinstance(other, Sequence):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a,b in zip(self, other))

    def timestamp_index(self):
        return ReplayTimestampIndex(self)

    def source_index(self):
        return ReplayTimestampIndex(self, column='source_key')

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._connection.close()
                self._directory.cleanup()

    def __del__(self):
        if hasattr(self, '_connection'):
            self.close()


class ReplayTimestampIndex(Mapping):
    def __init__(self, rows, column='stamp'):
        if column not in {'stamp', 'source_key'}:
            raise ValueError('derived_replay_event_index_invalid')
        self._rows = rows
        self._column = column

    def __getitem__(self, stamp):
        rows = self._rows
        with rows._lock:
            rows._check()
            count = rows._connection.execute(f'SELECT COUNT(*) FROM rows WHERE {self._column}=?', (stamp,)).fetchone()[0]
        if not count:
            raise KeyError(stamp)
        return ReplayClockRows(rows, stamp, count, column=self._column)

    def __iter__(self):
        rows = self._rows
        with rows._lock:
            rows._check()
            cursor = rows._connection.execute(f'SELECT {self._column} FROM rows WHERE {self._column} IS NOT NULL GROUP BY {self._column} ORDER BY MIN(ordinal)')
        try:
            while True:
                with rows._lock:
                    rows._check()
                    row = cursor.fetchone()
                if row is None:
                    break
                yield row[0]
        finally:
            with rows._lock:
                if not rows._closed:
                    cursor.close()

    def __len__(self):
        rows = self._rows
        with rows._lock:
            rows._check()
            return rows._connection.execute(f'SELECT COUNT(DISTINCT {self._column}) FROM rows').fetchone()[0]


class ReplayClockRows(Sequence):
    """A complete equal-clock batch, decoding each candidate only on demand."""
    def __init__(self, rows, stamp, count, column='stamp'):
        self._rows, self._stamp, self._count = rows, stamp, count
        self._column = column

    def __len__(self):
        return self._count

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        rows = self._rows
        with rows._lock:
            rows._check()
            record = rows._connection.execute(f'SELECT payload,checksum FROM rows WHERE {self._column}=? '
                'ORDER BY ordinal LIMIT 1 OFFSET ?', (self._stamp, index)).fetchone()
        if record is None:
            raise ValueError('derived_replay_event_row_missing')
        return _decode(*record)

    def iter_indexed(self):
        rows = self._rows
        with rows._lock:
            rows._check()
            cursor = rows._connection.execute(f'SELECT ordinal,payload,checksum FROM rows WHERE {self._column}=? ORDER BY ordinal', (self._stamp,))
        try:
            while True:
                with rows._lock:
                    rows._check()
                    record = cursor.fetchone()
                if record is None:
                    break
                yield record[0], _decode(*record[1:])
        finally:
            with rows._lock:
                if not rows._closed:
                    cursor.close()

    def __iter__(self):
        for _, row in self.iter_indexed():
            yield row

    def __eq__(self, other):
        if not isinstance(other, Sequence):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a,b in zip(self, other))


class ExactOccurrenceCounter:
    def __init__(self):
        self._directory = tempfile.TemporaryDirectory(prefix='studio-derived-ordinals-', dir=_event_temp_root())
        self._connection = sqlite3.connect(self._directory.name + '/counts.sqlite')
        self._connection.execute('PRAGMA journal_mode=DELETE')
        self._connection.execute('PRAGMA synchronous=OFF')
        self._connection.execute('PRAGMA cache_size=-2048')
        self._connection.execute('CREATE TABLE counts (payload TEXT PRIMARY KEY, n INTEGER NOT NULL)')

    def next(self, payload):
        return self._connection.execute('INSERT INTO counts VALUES (?,1) ON CONFLICT(payload) '
            'DO UPDATE SET n=n+1 RETURNING n-1', (payload,)).fetchone()[0]

    def close(self):
        self._connection.close()
        self._directory.cleanup()


def event_rows_like(rows):
    return ReplayEventRows(rows._timestamp_resolver) if isinstance(rows, ReplayEventRows) else []
