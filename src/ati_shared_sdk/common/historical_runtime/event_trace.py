"""Bounded passive observations from the existing historical execution owners.

Events are emitted where the shared kernel actually makes a decision or applies
an entry/exit. The recorder does not infer missing stages or execute a policy.
"""
from collections import Counter
from copy import deepcopy
import math
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import hashlib
import json

_active = ContextVar('native_historical_execution_trace', default=None)


class NativeExecutionTrace:
    def __init__(self, run_id, *, limit=5000, timeframe="5m"):
        if not isinstance(run_id, str) or not run_id or type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError('native_execution_trace_contract_invalid')
        self.run_id, self.limit, self.timeframe = run_id, limit, timeframe
        self.decision_time = None
        self.events, self.counts = [], Counter()
        self._digest = hashlib.sha256()
        self.observed_bars = 0
        self.final = False
        self.computations = Counter()
        self.computation_rows = Counter()
        self.node_performance = {}

    def record_node_performance(self, node_id, node_type, seconds):
        key = f"{node_id}|{node_type}"
        item = self.node_performance.setdefault(key, {"calls": 0, "seconds": 0.0})
        item['calls'] += 1
        item['seconds'] += seconds

    def emit(self, kind, *, timestamp=None, source_key=None, **facts):
        def safe(value):
            if isinstance(value, datetime): return value.isoformat()
            if isinstance(value, dict): return {k:safe(v) for k,v in value.items()}
            if isinstance(value, (tuple,list)): return [safe(v) for v in value]
            if isinstance(value, float) and not math.isfinite(value): return {'nonFinite': str(value)}
            if value is None or isinstance(value, (str, bool, int, float)): return value
            return {'unsupportedValueType': type(value).__name__}
        if kind in {'SIGNAL', 'OPPORTUNITY', 'RISK', 'ORDER'} and self.decision_time is not None:
            facts['sourceTimestamp'] = safe(timestamp)
            timestamp = self.decision_time
        event = {'sequence': sum(self.counts.values())+1, 'kind': kind, 'runId': self.run_id,
                 'eventTime': safe(timestamp), 'sourceSignalKey': source_key, 'facts': safe(facts)}
        encoded = json.dumps(event, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        self._digest.update(encoded+b'\n')
        self.counts[kind] += 1
        if kind == 'COMPUTATION':
            identity = '|'.join(str(facts.get(k) or '') for k in ('nodeId', 'computationId', 'implementation', 'implementationVersion', 'mode'))
            self.computations[identity] += 1
            self.computation_rows[identity] += facts['rowCount']
        if len(self.events) < self.limit:
            self.events.append(event)

    def snapshot(self):
        return {'schemaVersion': 'native-execution-trace.v1', 'runId': self.run_id,
            'coverage': 'ACTUAL_SHARED_KERNEL_OBSERVATIONS', 'observedBars': self.observed_bars,
            'sourceWindowCompleteness': 'OWNED_BY_HISTORICAL_DATA_ADMISSION',
            'finalChunkObserved': self.final, 'eventCount': sum(self.counts.values()),
            'counts': dict(self.counts),
            'computationMetrics': {'basis': 'ACTUAL_KERNEL_AND_FORMULA_EVALUATOR_INPUT_ROWS',
                'numericOperations': 'NOT_COUNTED', 'invocations': dict(self.computations),
                'inputRows': dict(self.computation_rows)},
            'eventStreamHash': self._digest.hexdigest(),
            'limit': self.limit, 'truncated': sum(self.counts.values()) > self.limit,
            'events': deepcopy(self.events)}


@contextmanager
def trace_scope(trace):
    token = _active.set(trace)
    try: yield trace
    finally: _active.reset(token)


def emit_trace(kind, **facts):
    trace = _active.get()
    if trace is not None:
        trace.emit(kind, **facts)


def record_node_performance(node_id, node_type, seconds):
    """Passive timing sidecar: never changes deterministic event evidence."""
    trace = _active.get()
    if trace is not None:
        trace.record_node_performance(node_id, node_type, seconds)


def trace_signal_batch(raw, bar, index):
    trace = _active.get()
    if trace is None:
        return raw
    trace.observed_bars += 1
    from ..order_lifecycle import historical_bar_close_time
    trace.decision_time = historical_bar_close_time(bar, trace.timeframe)
    if not isinstance(raw, dict): return raw
    candidates = raw.get('_backtestCandidates', [raw])
    for source in candidates:
        emit_trace('SIGNAL', timestamp=source.get('timestamp'), source_key=trace_source_key(source),
            barIndex=index, action=source.get('action'), symbol=source.get('symbol'))
    return raw


def trace_source_key(signal):
    """A sidecar identity; never inserted into a proposal or native intent hash."""
    if signal.get('sourceSignalKey'):
        return signal['sourceSignalKey']
    trace = _active.get()
    if trace is None:
        return None
    payload = json.dumps({'runId': trace.run_id, 'signal': dict(signal)}, sort_keys=True, default=str).encode()
    return hashlib.sha256(payload).hexdigest()
