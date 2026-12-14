"""Correlate option decisions across services sharing a monotonic clock."""

import json
import logging
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from ati_shared_sdk.app_logging.setup import OPTION_TIMING_LOGGER, OPTION_TIMING_RECORD

from .canonical import digest, utc_string


def _clock_id():
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        if not boot:
            raise ValueError('Missing kernel boot identity')
        try:
            offsets = Path('/proc/self/timens_offsets').read_text().splitlines()
            rows = (line.split() for line in offsets)
            seconds, nanoseconds = next(row[1:] for row in rows if row[:1] == ['monotonic'])
            nanos = int(nanoseconds)
            if not 0 <= nanos < 1_000_000_000:
                raise ValueError('Invalid monotonic offset')
            # Separate time namespaces on this boot can use the same clock offset.
            domain = f'monotonic-offset:{int(seconds) * 1_000_000_000 + nanos}'
        except (OSError, StopIteration, ValueError):
            domain = str(Path('/proc/self/ns/time').readlink())
        return sha256(f'{boot}:{domain}'.encode()).hexdigest()
    except (OSError, ValueError):
        return uuid4().hex


CLOCK_ID = _clock_id()
LOG_PREFIX = 'option_decision_latency '
_TIMING_LOG = logging.getLogger(OPTION_TIMING_LOGGER)
_TIMING_LOG.setLevel(logging.INFO)
_TIMING_LOG.propagate = False
if not any(isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
           for handler in _TIMING_LOG.handlers):
    _TIMING_LOG.addHandler(logging.StreamHandler())


def exit_trace(intent_id):
    return digest(['option-close', intent_id])


def order_attempt(order_group_id):
    return digest(['option-order', order_group_id])


def mark():
    return {'clock_id': CLOCK_ID, 'monotonic_ns': monotonic_ns(),
            'observed_at': utc_string(datetime.now(timezone.utc))}


def record(logger, trace_id, point, timestamp, **facts):
    """Emit one sample with no account identifiers, order payload, or prices."""
    sample = {'trace_id': trace_id, 'point': point, **timestamp, **facts}
    # Uvicorn configures its own INFO loggers while service modules can still
    # inherit root WARNING. Keep these samples visible without raising verbosity.
    sink = logger if logger.isEnabledFor(logging.INFO) else _TIMING_LOG
    sink.info('%s%s', LOG_PREFIX, json.dumps(sample, separators=(',', ':'), allow_nan=False),
              extra={OPTION_TIMING_RECORD: True})
