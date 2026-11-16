"""Designer defaults must not invalidate already accepted execution state."""
import hashlib
import json

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime import feature_config_registry as catalog
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import encode_replay_state, decode_replay_state
from test_computation_replay import config, rows


def checksum(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def legacy_catalog():
    # The pre-upgrade catalog API: no node-specific designer projection.
    payload = {'schemaVersion': 'computation_catalog.v2',
               'formulaLanguageVersion': catalog.FORMULA_COMPUTATION_LANGUAGE_VERSION,
               'items': INDICATOR_REGISTRY.catalog()}
    return {**payload, 'fingerprint': checksum(payload)}


def test_new_catalog_exposes_truthful_presentation_and_unchanged_execution_hashes():
    old = legacy_catalog()
    current = catalog.get_computation_catalog()
    assert current['executionFingerprint'] == old['fingerprint']
    assert catalog.get_execution_computation_catalog() == old
    assert current['fingerprint'] == checksum({k: v for k, v in current.items() if k != 'fingerprint'})
    assert current['fingerprint'] != current['executionFingerprint']


def test_old_plan_checkpoint_continues_under_new_catalog_without_reset(monkeypatch):
    cfg, data = config(), rows(170)
    original = legacy_catalog()
    with monkeypatch.context() as changed:
        changed.setattr(catalog, 'get_computation_catalog', lambda: original)
        old_plan = ComputationCompiler().compile(cfg)
    new_plan = ComputationCompiler().compile(cfg)
    assert old_plan.fingerprint == new_plan.fingerprint
    executor, state = ComputationExecutor(), {}
    variables = {'symbol': 'TEST', 'timeframe': '1m', '__replayIntervalSeconds__': 60}
    first = executor.execute(old_plan, data[:80], variables=variables, node_config=cfg, replay_state=state)
    restored = decode_replay_state(json.loads(json.dumps(encode_replay_state(state))))
    last = executor.execute(new_plan, data[80:], variables=variables, node_config=cfg, replay_state=restored)
    expected = executor.execute(new_plan, data, variables=variables, node_config=cfg)
    actual = {row['timestamp']: row for row in (*first.feature_rows, *last.feature_rows)}
    assert tuple(actual[row['timestamp']] for row in expected.feature_rows) == expected.feature_rows
    assert restored['count'] == len(data)
