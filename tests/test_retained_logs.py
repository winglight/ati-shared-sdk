import json
import os
from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.log_reader import LogReader, LogQuery, AggregateLogReader
from ati_shared_sdk.common.retained_logs import iter_retained_lines, RetainedLogError


def line(message, timestamp='2026-10-29T10:00:00+00:00', level='ERROR'):
    return json.dumps(dict(message=message, timestamp=timestamp, level=level, logger='worker')) + '\n'


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'logs' / 'worker' / 'worker.log'
    path.parent.mkdir(parents=True)
    path.write_text(line('active'))
    return path, tmp_path / 'logs'


def test_default_unchanged_and_opt_in_discovers_native_dates(source):
    path, root = source
    for suffix in ('2026-10-28', '2026-10-28_03', '2026-10-28_03-04', '2026-10-28_03-04-05'):
        path.with_name(path.name + '.' + suffix).write_text(line(suffix))
    for suffix in ('1', '2026-10-40', '2026-10-28.gz', '2026-10-28.secret', 'backup'):
        path.with_name(path.name + '.' + suffix).write_text(line('unrelated'))
    assert [e.message for e in LogReader(path).fetch(LogQuery()).entries] == ['active']
    result = LogReader(path, retained_root=root).fetch(LogQuery())
    assert len(result.entries) == 5
    assert 'unrelated' not in [e.message for e in result.entries]
    current = next(e for e in result.entries if e.message == 'active')
    assert current.sequence == 0 and not current.retained
    assert all(e.sequence < 0 for e in result.entries if e.retained)


def test_filtering_timezone_and_pagination(source):
    path, root = source
    archive = path.with_name(path.name + '.2026-10-28')
    archive.write_text(line('old error', '2026-10-28T08:00:00-07:00') + line('old info', '2026-10-28T16:00:00Z', 'INFO'))
    reader = LogReader(path, retained_root=root)
    query = LogQuery(page_size=1, start=datetime(2026,10,28,14,tzinfo=timezone.utc), end=datetime(2026,10,28,17,tzinfo=timezone.utc))
    first = reader.fetch(query)
    assert first.total == 2 and first.has_next
    assert first.entries[0].message == 'old info'
    assert reader.fetch(LogQuery(page=2, page_size=1, start=query.start, end=query.end)).entries[0].message == 'old error'
    assert reader.fetch(LogQuery(levels=('ERROR',), search='old')).total == 1


def test_no_current_file_and_repeated_lines_and_hardlink_dedup(source):
    path, root = source
    archive = path.with_name(path.name + '.2026-10-28')
    path.rename(archive)
    archive.write_text(line('same') * 2)
    os.link(archive, path.with_name(path.name + '.2026-10-27'))
    entries = LogReader(path, retained_root=root).fetch(LogQuery()).entries
    assert len(entries) == 2
    assert len({e.sequence for e in entries}) == 2


@pytest.mark.parametrize('kind', ['file', 'directory', 'root', 'outside'])
def test_no_symlinks_or_escape(source, tmp_path, kind):
    path, root = source
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'worker.log').write_text(line('private'))
    if kind == 'file':
        path.unlink(); path.symlink_to(outside / 'worker.log')
    elif kind == 'directory':
        path.unlink(); path.parent.rmdir(); path.parent.symlink_to(outside, target_is_directory=True)
    elif kind == 'root':
        linked = tmp_path / 'linked'; linked.symlink_to(root, target_is_directory=True)
        root = linked; path = root / 'worker' / 'worker.log'
    else:
        path = outside / 'worker.log'
    with pytest.raises(RetainedLogError, match='unsafe_path'):
        list(iter_retained_lines(path, root))


def test_limits_are_errors_not_silent_partial_results(source):
    path, root = source
    with pytest.raises(RetainedLogError, match='scan_limit'):
        list(iter_retained_lines(path, root, max_bytes=4))
    with pytest.raises(RetainedLogError, match='record_too_large'):
        list(iter_retained_lines(path, root, max_record_bytes=4))
    path.with_name(path.name + '.2026-10-28').write_text(line('old'))
    with pytest.raises(RetainedLogError, match='scan_limit'):
        list(iter_retained_lines(path, root, max_files=1))


def test_aggregate_retains_source_for_negative_archive_sequences(source):
    path, root = source
    path.with_name(path.name + '.2026-10-28').write_text(line('old'))
    reader = AggregateLogReader([('worker', LogReader(path, retained_root=root))])
    entries = reader.fetch(LogQuery()).entries
    assert {e.source_module for e in entries} == {'worker'}


def test_eof_bad_rows_empty_page_and_total(source):
    path, root = source
    path.with_name(path.name + '.2026-10-28').write_text('\n{broken json\n' + line('old').rstrip())
    reader = LogReader(path, retained_root=root)
    result = reader.fetch(LogQuery(page=20, page_size=1))
    assert result.total == 3 and result.entries == () and not result.has_next
    entries = reader.fetch(LogQuery()).entries
    assert {e.message for e in entries} == {'active', 'old', '{broken json'}
