"""Actual frozen six-node Z30 graph: map-key order cannot suppress signals.

The fixture is the full, unmodified frozen 2022 BASE definition. Input prices
are synthetic, sparse closed cash bars drawn from its own calendar predicates.
This verifies shared workflow semantics, not economic strategy performance.
"""
import asyncio
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re

import pytest

from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
    _extract_signal_rows,
)


FIXTURE = Path(__file__).parent / 'fixtures/z30_2022_frozen_base.json'
TARGET = '2022-01-03T14:34:00+00:00'
HISTORICAL_WINDOWS_ORDER = (
    'dailyMean', 'variancePart0', 'variancePart1', 'variancePart2',
    'dailyStd', 'dailyScore', 'entryLong', 'entryShort',
)


def _synthetic_rows(workflow):
    """Fixed origin, observed sessions, completed Dec 31 close shocks Jan 3."""
    clock = next(n for n in workflow['nodes'] if n['nodeId'] == 'clock')
    intervals = set()
    for computation in clock['config']['computations']:
        if computation['id'].startswith('cash_session_part_'):
            intervals.update(re.findall(
                r"input\.timestamp >= '([^']+)' and input\.timestamp < '([^']+)'",
                computation['parameters']['expression'],
            ))
    sessions = [(datetime.fromisoformat(a), datetime.fromisoformat(b))
                for a, b in sorted(intervals)
                if '2021-10-04' <= a[:10] <= '2022-01-04']
    assert len(sessions) == 65
    rows = []
    for opened, closed in sessions:
        for timestamp in (opened, opened + timedelta(minutes=4), closed - timedelta(minutes=1)):
            price = (130.0 if timestamp.isoformat() == '2021-12-31T20:59:00+00:00'
                     else 100.0)
            rows.append({
                'timestamp': timestamp.isoformat(), 'symbol': 'MNQ',
                'open': price, 'high': price, 'low': price, 'close': price,
                'volume': 100.0,
            })
    assert len(rows) == 195
    return rows


def _run(workflow, rows):
    result = asyncio.run(StrategyStudioWorkflowEngine().run(
        StrategyStudioWorkflowDefinition.model_validate(workflow),
        inputs={'bars': rows, 'symbol': 'MNQ', 'timeframe': '1m'},
        variables={'runtimeMode': 'backtest', 'symbol': 'MNQ',
                   'timeframe': '1m', 'timezone': 'America/New_York'},
        trusted_internal_replay=True,
    ))
    assert result.status == 'completed', result.error
    assert [n.node_id for n in result.node_runs] == [
        'bars', 'clock', 'cash_state', 'daily_score', 'decision', 'signals',
    ]
    assert all(n.status == 'completed' and n.error is None for n in result.node_runs)
    return result


def _features(result, node_id):
    return next(n.output['data']['featureRows'] for n in result.node_runs
                if n.node_id == node_id)


@pytest.fixture(scope='module')
def frozen_graph():
    raw = FIXTURE.read_bytes()
    # Immutable evidence copied from the candidate's full DEFINITION response.
    assert hashlib.sha256(raw).hexdigest() == '3ac2c461f740ed6ee9134e8d591d957e2b71d05ea0133c4758dfe5440f8a14ce'
    return json.loads(raw)


@pytest.fixture(scope='module', params=['historical_order_control', 'canonical_roundtrip', 'frozen'])
def replay(request, frozen_graph):
    workflow = json.loads(json.dumps(frozen_graph))
    if request.param == 'historical_order_control':
        # Test-only control: reproduce the historical insertion order while
        # preserving every expression/value. Production fixture stays intact.
        score = next(n['config'] for n in workflow['nodes'] if n['nodeId'] == 'daily_score')
        score['windows'] = {key: score['windows'][key] for key in HISTORICAL_WINDOWS_ORDER}
    elif request.param == 'canonical_roundtrip':
        workflow = json.loads(json.dumps(workflow, sort_keys=True))
    assert workflow == frozen_graph
    before = json.dumps(workflow)
    rows = _synthetic_rows(workflow)
    result = _run(workflow, rows)
    assert json.dumps(workflow) == before
    yield workflow, rows, result
    assert json.dumps(workflow) == before


def test_real_six_node_graph_has_one_causal_2022_short(replay):
    _, rows, result = replay
    signals = _extract_signal_rows(result.output)
    assert len(signals) == 1
    signal = signals[0]
    assert signal['timestamp'] == TARGET
    assert signal['action'] == 'SELL' and signal['side'] == 'short'
    assert signal['metadata']['dailyScore'] == pytest.approx(5.385164807134505)
    assert all(signal['timestamp'][:4] == '2022' for signal in signals)
    target_index = next(i for i, row in enumerate(rows) if row['timestamp'] == TARGET)
    target = _features(result, 'daily_score')[target_index]
    assert target['completedCashSessions'] == 63
    assert target['cashClose0'] == 130.0
    assert all(target[f'cashClose{i}'] == 100.0 for i in range(1, 30))
    assert target['dailyMean'] == 101.0
    assert target['dailyStd'] == pytest.approx(5.385164807134504)
    assert target['entryLong'] is False and target['entryShort'] is True
    assert target['cashRth'] and target['entryDecision'] and target['scoredEntryWindow']
    assert target['availableAt'] == '2022-01-03T14:35:00+00:00'


def test_real_graph_prefix_and_future_prices_cannot_change_past_signals(replay):
    workflow, rows, result = replay
    target_index = next(i for i, row in enumerate(rows) if row['timestamp'] == TARGET)
    expected = [s for s in _extract_signal_rows(result.output) if s['timestamp'] <= TARGET]
    assert len(expected) == 1  # No vacuous parity with a broken zero-signal graph.
    prefix = _run(workflow, rows[:target_index + 1])
    assert _extract_signal_rows(prefix.output) == expected
    future_rows = json.loads(json.dumps(rows))
    for row in future_rows[target_index + 1:]:
        row.update(open=700.0, high=700.0, low=700.0, close=700.0)
    future = _run(workflow, future_rows)
    assert [s for s in _extract_signal_rows(future.output) if s['timestamp'] <= TARGET] == expected


@pytest.mark.parametrize('node_id,upstream', [('cash_state', 'clock'), ('daily_score', 'cash_state')])
def test_real_state_machine_serialized_checkpoint_matches_batch(replay, node_id, upstream):
    workflow, rows, result = replay
    config = next(n['config'] for n in workflow['nodes'] if n['nodeId'] == node_id)
    inputs = _features(result, upstream)
    target_index = next(i for i, row in enumerate(rows) if row['timestamp'] == TARGET)
    canonical = scan_state_machine(inputs, config)
    checkpoint = None
    combined = []
    for start, end in [(0, 47), (47, target_index), (target_index, len(inputs))]:
        part = scan_state_machine(inputs[start:end], config, checkpoints=checkpoint)
        combined.extend(part.feature_rows)
        checkpoint = json.loads(json.dumps(part.checkpoints))
    assert combined == canonical.feature_rows
    assert checkpoint == json.loads(json.dumps(canonical.checkpoints))
