"""Deterministic synthetic bars for the frozen SPY shock-rebound graph.

These are correctness/performance fixtures, not production market data or an
investment result. Exchange-local times cross DST; weekdays are synthetic
sessions and intentionally do not claim holiday/calendar completeness.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
from zoneinfo import ZoneInfo


def workflow_payload():
    return json.loads((Path(__file__).resolve().parents[1] / 'tests/fixtures/spy_shock_rebound_workflow.json').read_text())


def bars(count: int):
    rng = random.Random(20261014)
    local = datetime(2021, 10, 11, 9, 30, tzinfo=ZoneInfo('America/New_York'))
    price = 450.0
    result = []
    for index in range(count):
        session_index, minute = divmod(index, 390)
        if index and not minute:
            local += timedelta(days=1)
            while local.weekday() > 4:
                local += timedelta(days=1)
        # Exercise both signs and accepted/rejected neighboring shock events.
        change = rng.gauss(0.0, 0.0006)
        if minute in (90, 105, 140, 210, 300) and session_index >= 60:
            change += -0.008 if (session_index + minute) % 3 else 0.008
        price *= 1.0 + change
        stamp = (local + timedelta(minutes=minute)).astimezone(timezone.utc)
        result.append({'timestamp': stamp.isoformat(), 'symbol': 'SPY', 'timeframe': '1m',
                       'open': price, 'high': price * 1.001, 'low': price * 0.999,
                       'close': price, 'volume': 1000.0})
    return result
