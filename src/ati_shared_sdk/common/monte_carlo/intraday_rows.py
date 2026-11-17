"""Attempt-owned complete derived rows; public Monte Carlo inputs stay intact."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pydantic_core import TzInfo
import pickle

from ..historical_runtime.event_rows import ReplayEventRows
from ..prop_path_rows import _Rows


def fixed_clock(value):
    # Unknown datetime/tz subclasses may have custom comparison or pickle
    # behavior. Preserve the original in-memory path for those inputs.
    return value is None or (type(value) is datetime and
        (value.tzinfo is None or type(value.tzinfo) in (timezone, TzInfo)))


def storage_clock(value):
    # Pydantic's fixed offset compares like datetime.timezone. Convert only
    # this known fixed type so the shared external sorter can use its clock.
    if type(value.tzinfo) is TzInfo:
        return value.replace(tzinfo=timezone(value.utcoffset()))
    return value


@contextmanager
def intraday_trade_rows(count):
    # Keep small reports on the existing path. Large reports retain every row
    # on disk; the existing store checks integrity and cleans up on any exit.
    if count <= 256:
        yield []
    else:
        with closing(ReplayEventRows()) as rows:
            yield rows


class _MemoryPartition(list):
    def keep(self, ordinal, row):
        self.append(row)


class _DiskPartition:
    """Complete selection by source identity, never a second payload copy."""

    def __init__(self, rows, partition):
        self.rows, self.partition, self.count = rows, partition, 0

    def __len__(self):
        return self.count

    def keep(self, ordinal, row):
        self.rows.db.execute('INSERT INTO intraday_partition VALUES(?,?)', (ordinal, self.partition))
        self.count += 1

    def __iter__(self):
        cursor = self.rows.db.execute(
            'SELECT r.payload FROM rows r JOIN intraday_partition p ON r.n=p.n '
            'WHERE p.partition=? ORDER BY r.clock,r.n', (self.partition,))
        consumed = 0
        try:
            for (payload,) in cursor:
                consumed += 1
                yield pickle.loads(payload)
            if consumed != self.count:
                raise ValueError('intraday_partition_row_missing')
        finally:
            cursor.close()


def _indexed_rows(rows):
    cursor = rows.db.execute('SELECT n,payload FROM rows ORDER BY clock,n')
    consumed = 0
    try:
        for ordinal, payload in cursor:
            consumed += 1
            yield ordinal, pickle.loads(payload)
        if consumed != len(rows):
            raise ValueError('intraday_source_row_missing')
    finally:
        cursor.close()


@contextmanager
def intraday_partitions(ordered):
    if not isinstance(ordered, _Rows):
        yield enumerate(ordered), _MemoryPartition(), _MemoryPartition()
        return
    db = ordered.db
    db.execute('CREATE TABLE intraday_partition(n INTEGER PRIMARY KEY, partition INTEGER NOT NULL)')
    iterator = _indexed_rows(ordered)
    try:
        yield iterator, _DiskPartition(ordered, 0), _DiskPartition(ordered, 1)
    finally:
        iterator.close()
        db.execute('DROP TABLE intraday_partition')
