import json
import logging
import os
from pathlib import Path
import subprocess
import sys

import pytest

from ati_shared_sdk.common.options import latency
from ati_shared_sdk.common.options.latency import LOG_PREFIX, mark, record


def test_timing_sample_survives_service_warning_threshold():
    source = Path(__file__).resolve().parents[1] / 'src'
    pythonpath = os.pathsep.join(filter(None, (str(source), os.environ.get('PYTHONPATH'))))
    result = subprocess.run([sys.executable, '-c', '''
import logging
from ati_shared_sdk.common.options.latency import record

logger = logging.getLogger('orders.options_inbox')
timestamp = {'clock_id': 'host', 'monotonic_ns': 123, 'observed_at': '2026-12-14T15:00:00Z'}
record(logger, 'sample-trace', 'NATIVE_SEND_GATE_CONSUMED', timestamp, environment='PAPER')
logger.info('unrelated service message')
'''], env={**os.environ, 'PYTHONPATH': pythonpath}, capture_output=True, text=True, check=True)

    line, = result.stderr.splitlines()
    assert line.startswith(LOG_PREFIX)
    assert json.loads(line.removeprefix(LOG_PREFIX)) == {
        'trace_id': 'sample-trace', 'point': 'NATIVE_SEND_GATE_CONSUMED', 'environment': 'PAPER',
        'clock_id': 'host', 'monotonic_ns': 123, 'observed_at': '2026-12-14T15:00:00Z',
    }
    assert not result.stdout


def test_timing_sample_uses_configured_service_logging_once(capfd, caplog):
    logger = logging.getLogger('tests.options_latency.service_info')
    caplog.set_level(logging.INFO, logger=logger.name)

    record(logger, 'sample-trace', 'EXECUTION_RETAINED', mark())

    sample, = caplog.records
    assert sample.name == logger.name
    assert sample.getMessage().startswith(LOG_PREFIX)
    assert not capfd.readouterr().err


@pytest.mark.parametrize('level', ['WARNING', 'INFO'])
def test_timing_samples_survive_process_restart_in_configured_rotating_log(tmp_path, level):
    script = '''
import logging
import sys
from ati_shared_sdk.app_logging import LoggingConfig, setup_logging

setup_logging(LoggingConfig(module_name='orders', log_dir=sys.argv[1], level=sys.argv[2],
                            handler_logger_name='orders.options'))
from ati_shared_sdk.common.options.latency import mark, record

log = logging.getLogger('orders.options.inbox')
log.info('ordinary info')
record(log, sys.argv[3], 'EXECUTION_RETAINED', mark(), environment='PAPER')
'''
    for identity in ('before-restart', 'after-restart'):
        result = subprocess.run([sys.executable, '-c', script, str(tmp_path), level, identity],
                                capture_output=True, text=True, check=True)
        assert result.stderr.count(LOG_PREFIX) == int(level == 'WARNING')

    messages = [json.loads(line)['message'] for line in (tmp_path / 'orders.log').read_text().splitlines()]
    identities = [json.loads(message.removeprefix(LOG_PREFIX))['trace_id']
                  for message in messages if message.startswith(LOG_PREFIX)]
    assert identities == ['before-restart', 'after-restart']
    assert ('ordinary info' in messages) == (level == 'INFO')


def test_monotonic_identity_uses_boot_and_offset_across_time_namespaces(tmp_path, monkeypatch):
    monkeypatch.setattr(latency, 'Path', lambda path: tmp_path / path.removeprefix('/proc/'))
    boot = tmp_path / 'sys/kernel/random/boot_id'
    boot.parent.mkdir(parents=True)
    boot.write_text('first-boot\n')
    namespace = tmp_path / 'self/ns/time'
    namespace.parent.mkdir(parents=True)
    namespace.symlink_to('time:[100]')
    offsets = tmp_path / 'self/timens_offsets'
    offsets.write_text('monotonic 0 0\nboottime 0 0\n')
    first = latency._clock_id()

    namespace.unlink()
    namespace.symlink_to('time:[200]')
    offsets.write_text('boottime 60 0\nmonotonic       0  0\n')
    assert latency._clock_id() == first

    offsets.write_text('monotonic -1 999999999\nboottime 0 0\n')
    assert latency._clock_id() != first

    offsets.write_text('monotonic 0 0\nboottime 0 0\n')
    boot.write_text('next-boot\n')
    assert latency._clock_id() != first


def test_unknown_offset_preserves_namespace_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(latency, 'Path', lambda path: tmp_path / path.removeprefix('/proc/'))
    boot = tmp_path / 'sys/kernel/random/boot_id'
    boot.parent.mkdir(parents=True)
    boot.write_text('first-boot\n')
    namespace = tmp_path / 'self/ns/time'
    namespace.parent.mkdir(parents=True)
    namespace.symlink_to('time:[100]')
    (tmp_path / 'self/timens_offsets').write_text('monotonic 0 invalid\n')
    first = latency._clock_id()
    assert latency._clock_id() == first

    namespace.unlink()
    namespace.symlink_to('time:[200]')
    assert latency._clock_id() != first
