from __future__ import annotations

import pytest

from ati_shared_sdk.common.ml_model_runtime import (
    MlModelRuntimeError,
    map_candidate_filter_decision,
    score_logistic_model_scalar,
)


def _model() -> dict:
    return {
        "schemaVersion": "ati-logistic-model.v1",
        "algorithm": "LOGISTIC_REGRESSION_GRADIENT_DESCENT",
        "featureNames": ["a", "b"],
        "weights": [1.0, -0.5],
        "intercept": 0.1,
        "normalization": {"mean": [0.0, 1.0], "scale": [1.0, 2.0]},
    }


def _policy() -> dict:
    return {
        "schemaVersion": "ml-decision-policy.v1",
        "decisionContract": "CANDIDATE_FILTER",
        "mapping": {
            "acceptWhen": {"gte": 0.6},
            "vetoWhen": {"lt": 0.4},
            "uncertainAction": "VETO",
        },
    }


def test_scalar_logistic_runtime_and_candidate_filter_mapping() -> None:
    score = score_logistic_model_scalar(
        _model(), [1.0, 1.0], feature_names=["a", "b"]
    )

    assert score == pytest.approx(0.7502601055951177)
    assert map_candidate_filter_decision(_policy(), score) == "ACCEPT"
    assert map_candidate_filter_decision(_policy(), 0.5) == "VETO"


def test_scalar_logistic_runtime_fails_closed_on_contract_drift() -> None:
    model = _model()
    model["featureNames"] = ["b", "a"]
    with pytest.raises(MlModelRuntimeError, match="contract_invalid"):
        score_logistic_model_scalar(
            model, [1.0, 1.0], feature_names=["a", "b"]
        )

    policy = _policy()
    policy["mapping"]["uncertainAction"] = "BYPASS_MODEL"
    with pytest.raises(MlModelRuntimeError, match="policy_invalid"):
        map_candidate_filter_decision(policy, 0.5)
