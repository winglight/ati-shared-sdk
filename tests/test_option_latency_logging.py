import json
import logging
import os
from pathlib import Path
import subprocess
import sys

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
