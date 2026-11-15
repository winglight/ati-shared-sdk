"""Private complete account-path storage; public report/MC contracts unchanged."""
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from pathlib import Path
import pickle
import sqlite3
from tempfile import TemporaryDirectory

from .historical_runtime.event_rows import _event_temp_root


class _Rows(Sequence):
    def __init__(self, db, count, day=None):
        self.db, self.count, self.day = db, count, day

    def __len__(self):
        return self.count

    def __iter__(self):
        query = 'SELECT payload FROM rows'
        parameters = ()
        if self.day is not None:
            query += ' WHERE day=?'
            parameters = (self.day,)
        cursor = self.db.execute(query + ' ORDER BY clock,n', parameters)
        try:
            for (payload,) in cursor:
                yield pickle.loads(payload)
        finally:
            cursor.close()

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError(index)
        query = 'SELECT payload FROM rows'
        parameters = ()
        if self.day is not None:
            query += ' WHERE day=?'
            parameters = (self.day,)
        payload = self.db.execute(query + ' ORDER BY clock,n LIMIT 1 OFFSET ?', parameters + (index,)).fetchone()[0]
        return pickle.loads(payload)


class _Groups(Mapping):
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        cursor = self.rows.db.execute('SELECT day FROM groups ORDER BY day')
        try:
            for (day,) in cursor:
                yield date.fromordinal(day)
        finally:
            cursor.close()

    def __len__(self):
        return self.rows.db.execute('SELECT COUNT(*) FROM groups').fetchone()[0]

    def __getitem__(self, day):
        record = self.rows.db.execute('SELECT count FROM groups WHERE day=?', (day.toordinal(),)).fetchone()
        if record is None:
            raise KeyError(day)
        return _Rows(self.rows.db, record[0], day.toordinal())


def session_groups(path, session_date, timezone_name, reopen):
    if not isinstance(path, _Rows):
        from collections import defaultdict
        result = defaultdict(list)
        for point in path:
            result[session_date(point['timestamp'], timezone_name, reopen)].append(point)
        return result
    db = path.db
    db.execute('CREATE TABLE groups(day INTEGER PRIMARY KEY, count INTEGER)')
    # Preserve original sorted path traversal and timezone/error evaluation order.
    cursor = db.execute('SELECT n,payload FROM rows ORDER BY clock,n')
    try:
        for n, payload in cursor:
            point = pickle.loads(payload)
            day = session_date(point['timestamp'], timezone_name, reopen).toordinal()
            db.execute('UPDATE rows SET day=? WHERE n=?', (day,n))
            db.execute('INSERT INTO groups VALUES(?,1) ON CONFLICT(day) DO UPDATE SET count=count+1', (day,))
    finally:
        cursor.close()
    db.execute('CREATE INDEX session_clock ON rows(day,clock,n)')
    return _Groups(path)


@contextmanager
def normalized_path(source, normalize):
    if type(source) in (list, tuple) and len(source) <= 256:
        yield normalize(source)
        return
    with TemporaryDirectory(prefix='prop-path-', dir=_event_temp_root()) as directory:
        db = sqlite3.connect(str(Path(directory) / 'path.sqlite'))
        try:
            db.execute('PRAGMA cache_size=-1024')
            db.execute('PRAGMA temp_store=FILE')
            db.execute('CREATE TABLE rows(n INTEGER PRIMARY KEY, clock INTEGER, payload BLOB, day INTEGER)')
            count = 0
            iterator = iter(source)
            for item in iterator:
                for point in normalize([item]):
                    timestamp = point['timestamp']
                    if type(timestamp) is not datetime or type(timestamp.tzinfo) is not timezone:
                        # Preserve Python's exact custom-tz/fold comparison and
                        # avoid requiring custom objects to be pickleable.
                        values = [pickle.loads(row[0]) for row in db.execute('SELECT payload FROM rows ORDER BY n')]
                        values.append(point)
                        for remaining in iterator:
                            values.extend(normalize([remaining]))
                        values.sort(key=lambda row: row['timestamp'])
                        yield values
                        return
                    offset = timestamp.utcoffset()
                    clock = (((timestamp.toordinal()*86400 + timestamp.hour*3600 + timestamp.minute*60 + timestamp.second)*1000000 + timestamp.microsecond)
                             - ((offset.days*86400 + offset.seconds)*1000000 + offset.microseconds))
                    db.execute('INSERT INTO rows VALUES(?,?,?,NULL)', (count,clock,pickle.dumps(point,protocol=pickle.HIGHEST_PROTOCOL)))
                    count += 1
            db.execute('CREATE INDEX path_clock ON rows(clock,n)')
            yield _Rows(db,count)
        finally:
            db.close()


class _Block(Sequence):
    def __init__(self, points, prior):
        self.points, self.prior = points, prior

    def __len__(self):return len(self.points)
    def __iter__(self):
        for point in self.points:yield float(point['equity']) - self.prior
    def __getitem__(self, index):
        if isinstance(index,slice):return [self[i] for i in range(*index.indices(len(self)))]
        return float(self.points[index]['equity']) - self.prior


class _Blocks(Sequence):
    def __init__(self, groups, initial_balance):
        self.groups = groups
        db = groups.rows.db
        db.execute('CREATE TABLE blocks(n INTEGER PRIMARY KEY, day INTEGER, prior BLOB)')
        prior = initial_balance
        for n, day in enumerate(groups):
            db.execute('INSERT INTO blocks VALUES(?,?,?)', (n,day.toordinal(),pickle.dumps(prior)))
            prior = float(groups[day][-1]['equity'])
        self.count = len(groups)

    def __len__(self):return self.count
    def __getitem__(self, index):
        if isinstance(index,slice):return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:index += len(self)
        if index < 0 or index >= len(self):raise IndexError(index)
        day, prior = self.groups.rows.db.execute('SELECT day,prior FROM blocks WHERE n=?',(index,)).fetchone()
        return _Block(self.groups[date.fromordinal(day)],pickle.loads(prior))


@contextmanager
def day_blocks(source, *, normalize, session_date, initial_balance, timezone_name, session_reopen_time):
    with normalized_path(source,normalize) as path:
        hour, minute = (int(part) for part in session_reopen_time.split(':', 1))
        groups = session_groups(path,session_date,timezone_name,time(hour,minute))
        if isinstance(groups,_Groups):
            yield _Blocks(groups,initial_balance)
        else:
            blocks=[]
            prior=initial_balance
            for day in sorted(groups):
                points=groups[day]
                blocks.append([float(point['equity'])-prior for point in points])
                prior=float(points[-1]['equity'])
            yield blocks
