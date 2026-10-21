"""Actual device execution and portable shared-scorer checks, no market data."""
import os
import numpy as np
import pytest
from ati_shared_sdk.common.ml_offline_rl_training import fit_discrete_offline_policy
from ati_shared_sdk.common.ml_model_runtime import score_discrete_target_position_policy


def transitions():
    return [{"split": "TRAIN", "state": [float(a), float(i % 2)],
        "nextState": [float(a), float(i % 2)], "action": a,
        "reward": .1 if a else 0., "terminal": True}
        for i in range(30) for a in (-1, 0, 1)]


def score(candidate, values):
    names = ['signal', 'position']
    model = {**candidate, 'schemaVersion': 'ati-discrete-target-position-policy.v1',
        'algorithm': candidate['implementation'], 'actions': [-1,0,1], 'featureNames': names}
    return score_discrete_target_position_policy(model, values, feature_names=names)


def fit(algorithm, accelerator, **kw):
    return fit_discrete_offline_policy(transitions(), algorithm=algorithm,
        accelerator=accelerator, discount=.99, expectile=.7, seed=7, **kw)


@pytest.mark.parametrize("algorithm", ["IQL", "CQL"])
def test_cpu_fit_is_repeatable_portable_and_reports_progress(algorithm):
    updates = []
    a = fit(algorithm, "CPU", progress=lambda *args: updates.append(args))
    b = fit(algorithm, "CPU")
    assert a == b
    assert {u[0] for u in updates} == {"OFFLINE_RL_FIT", "OFFLINE_RL_ACTOR_FIT"}
    assert set(a['trainingDiagnostics']['execution']['tensorDevices'].values()) == {'cpu'}
    assert a['trainingDiagnostics']['execution']['cudaSynchronized'] is False
    assert a['trainingDiagnostics']['conservativeWeight'] == (.1 if algorithm == 'CQL' else 0.)
    for action in (-1, 0, 1):
        target, _, probabilities = score(a, [float(action), 0.])
        assert target == action
        assert sum(probabilities) == pytest.approx(1.)


@pytest.mark.parametrize("algorithm", ["IQL", "CQL"])
def test_real_cuda_fit_matches_cpu_shared_core(algorithm):
    if os.environ.get('RUN_ML_CUDA_TESTS') != '1':
        pytest.skip('Explicit real CUDA acceptance required')
    import torch
    assert torch.cuda.is_available(), 'Real GPU required; do not skip or fall back'
    cpu, gpu = fit(algorithm, 'CPU'), fit(algorithm, 'GPU')
    execution = gpu['trainingDiagnostics']['execution']
    assert set(execution['tensorDevices'].values()) == {'cuda:0'}
    assert execution['cudaSynchronized'] and execution['cudaPeakAllocatedBytes'] > 0
    for part in ('policy', 'critic', 'normalization'):
        for name in cpu[part]:
            np.testing.assert_allclose(cpu[part][name], gpu[part][name], atol=1e-9, rtol=1e-8)
    for action in (-1, 0, 1):
        c = score(cpu, [float(action), 0.])
        g = score(gpu, [float(action), 0.])
        assert c[0] == g[0] == action
        np.testing.assert_allclose(c[2], g[2], atol=1e-10)


def test_cuda_unavailable_fails_instead_of_using_cpu(monkeypatch):
    import torch
    monkeypatch.setattr(torch.cuda, 'is_available', lambda: False)
    with pytest.raises(ValueError, match='cuda_runtime_unavailable'):
        fit('IQL', 'GPU')


def test_holdout_or_validation_cannot_enter_training():
    rows = transitions()
    rows[-1]['split'] = 'VALIDATION'
    with pytest.raises(ValueError, match='train_only'):
        fit_discrete_offline_policy(rows, algorithm='IQL', accelerator='CPU', discount=.99, expectile=.7, seed=7)
