from __future__ import annotations

import pytest

from ati_shared_sdk.common.ml_model_runtime import (
    MlModelRuntimeError,
    map_candidate_filter_decision,
    map_signal_score_decision,
    map_target_position_decision,
    score_discrete_target_position_policy,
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


def test_signal_score_policy_maps_probability_to_standard_signal() -> None:
    policy = {
        "schemaVersion": "ml-decision-policy.v1",
        "decisionContract": "SIGNAL_SCORE",
        "mapping": {
            "longWhen": {"gte": 0.6},
            "shortWhen": {"lte": 0.4},
            "otherwise": "NO_SCORE",
            "missingInputAction": "NO_SCORE",
            "modelLoadFailureAction": "NO_SCORE",
        },
    }

    assert map_signal_score_decision(policy, 0.8) == "BUY"
    assert map_signal_score_decision(policy, 0.2) == "SELL"
    assert map_signal_score_decision(policy, 0.5) == "NO_SCORE"


@pytest.mark.parametrize(
    "mapping",
    (
        {
            "longWhen": {"gte": 0.4},
            "shortWhen": {"lte": 0.6},
            "otherwise": "NO_SCORE",
            "missingInputAction": "NO_SCORE",
            "modelLoadFailureAction": "NO_SCORE",
        },
        {
            "longWhen": {"gte": 0.6},
            "shortWhen": {"lte": 0.4},
            "otherwise": "BUY",
            "missingInputAction": "NO_SCORE",
            "modelLoadFailureAction": "NO_SCORE",
        },
    ),
)
def test_signal_score_policy_fails_closed_on_invalid_mapping(mapping: dict) -> None:
    with pytest.raises(MlModelRuntimeError, match="local_signal_score_policy_invalid"):
        map_signal_score_decision(
            {
                "schemaVersion": "ml-decision-policy.v1",
                "decisionContract": "SIGNAL_SCORE",
                "mapping": mapping,
            },
            0.5,
        )


def test_discrete_target_position_policy_returns_only_registered_actions() -> None:
    model = {
        "schemaVersion": "ati-discrete-target-position-policy.v1",
        "algorithm": "LINEAR_DISCRETE_IQL_V1",
        "featureNames": ["trend@t-0", "current_position@t-0"],
        "observationLookbackBars": 1,
        "actions": [-1, 0, 1],
        "normalization": {"mean": [0.0, 0.0], "scale": [1.0, 1.0]},
        "policy": {
            "weights": [[-1.0, 0.0], [0.0, 0.0], [1.0, 0.0]],
            "bias": [0.0, 0.0, 0.0],
        },
    }
    policy = {
        "schemaVersion": "ml-decision-policy.v1",
        "decisionContract": "TARGET_POSITION",
        "mapping": {
            "allowedPositions": [-1, 0, 1],
            "invalidAction": "FLAT",
            "missingInputAction": "FLAT",
            "modelLoadFailureAction": "FLAT",
            "orderAuthority": "NONE",
        },
    }

    target, confidence, probabilities = score_discrete_target_position_policy(
        model,
        [2.0, 0.0],
        feature_names=["trend@t-0", "current_position@t-0"],
    )

    assert target == 1
    assert confidence == max(probabilities)
    assert sum(probabilities) == pytest.approx(1.0)
    assert map_target_position_decision(policy, target) == 1
    assert map_target_position_decision(policy, 2) == 0


def test_target_position_policy_rejects_contract_or_authority_drift() -> None:
    policy = {
        "schemaVersion": "ml-decision-policy.v1",
        "decisionContract": "TARGET_POSITION",
        "mapping": {
            "allowedTargetPositions": [-1, 0, 1],
            "invalidAction": "FLAT",
            "missingInputAction": "FLAT",
            "modelLoadFailureAction": "FLAT",
            "orderAuthority": "NONE",
        },
    }

    with pytest.raises(MlModelRuntimeError, match="local_target_position_policy_invalid"):
        map_target_position_decision(policy, 1)

    policy["mapping"]["allowedPositions"] = [-1, 0, 1]
    policy["mapping"].pop("allowedTargetPositions")
    policy["mapping"]["orderAuthority"] = "BROKER"
    with pytest.raises(MlModelRuntimeError, match="local_target_position_policy_invalid"):
        map_target_position_decision(policy, 1)


def test_target_position_manifest_separates_raw_features_from_model_coordinates():
    from ati_shared_sdk.common.ml_model_runtime import target_position_observation_members
    model={'observationLookbackBars':2,'featureNames':[
        'trend_slope_24@t-1','session_progress@t-1','current_position@t-1',
        'trend_slope_24@t-0','session_progress@t-0','current_position@t-0']}
    assert target_position_observation_members(model)==['trend_slope_24','session_progress']
    model['featureNames'][3]='session_progress@t-0'
    with pytest.raises(MlModelRuntimeError,match='observation_contract_invalid'):
        target_position_observation_members(model)


@pytest.mark.parametrize('names,lookback', [(['trend'],32),(['trend@t-0'],1),
    (['trend@t-0','current_position@t-0'],2),(['trend@t-0','current_position@t-0'],True)])
def test_target_position_manifest_rejects_ambiguous_observation_contract(names,lookback):
    from ati_shared_sdk.common.ml_model_runtime import target_position_observation_members
    with pytest.raises(MlModelRuntimeError,match='observation_contract_invalid'):
        target_position_observation_members({'featureNames':names,'observationLookbackBars':lookback})
