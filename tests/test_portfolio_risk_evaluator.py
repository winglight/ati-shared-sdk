from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.portfolio_projection import project_worst_case_portfolio
from ati_shared_sdk.common.portfolio_risk import (
    RiskSubjectRefV1,
    build_portfolio_risk_policy,
)
from ati_shared_sdk.common.portfolio_risk_evaluator import (
    PortfolioRiskEvaluationV1,
    PortfolioRiskModelInputsV1,
    build_portfolio_risk_model_inputs,
    evaluate_portfolio_risk_shadow,
)
from ati_shared_sdk.common.portfolio_state import build_portfolio_state_snapshot


def _snapshot(**overrides):
    payload = {
        "snapshot_id": "portfolio-snapshot:risk:1",
        "state_version": 1,
        "account_id": "account:paper:1",
        "base_currency": "USD",
        "cash": "100000",
        "equity": "100000",
        "buying_power": "200000",
        "margin_used": "1000",
        "physical_positions": [
            {
                "schemaVersion": "position.v2",
                "positionId": "position:mnq",
                "instrumentId": "instrument:MNQ",
                "executionTargetId": "execution-target:paper:1",
                "quantityDecimal": "1",
                "averagePriceDecimal": "20000",
                "realizedPnlDecimal": "0",
                "unrealizedPnlDecimal": "0",
                "settlementCurrency": "USD",
                "eventTime": "2026-08-02T01:00:00Z",
                "availableAt": "2026-08-02T01:00:01Z",
            }
        ],
        "strategy_allocations": [
            {
                "schemaVersion": "allocation.v1",
                "allocationId": "allocation:mnq",
                "deploymentId": "deployment:mnq:1",
                "positionGroupId": "position-group:mnq:1",
                "instrumentId": "instrument:MNQ",
                "quantityDecimal": "1",
                "costBasisDecimal": "20000",
                "realizedPnlDecimal": "0",
                "eventTime": "2026-08-02T01:00:00Z",
                "availableAt": "2026-08-02T01:00:01Z",
            }
        ],
        "position_groups": [
            {
                "schemaVersion": "position-group.v1",
                "positionGroupId": "position-group:mnq:1",
                "deploymentId": "deployment:mnq:1",
                "groupType": "single_asset",
                "status": "OPEN",
                "instrumentIds": ["instrument:MNQ"],
                "allocationIds": ["allocation:mnq"],
                "eventTime": "2026-08-02T01:00:00Z",
                "availableAt": "2026-08-02T01:00:01Z",
            }
        ],
        "prices": [
            {
                "schemaVersion": "portfolio-price.v1",
                "instrumentId": "instrument:MNQ",
                "priceDecimal": "20000",
                "priceMultiplierDecimal": "2",
                "settlementCurrency": "USD",
                "sourceId": "mark:MNQ",
                "eventTime": "2026-08-02T01:00:30Z",
                "availableAt": "2026-08-02T01:00:31Z",
            }
        ],
        "price_freshness_seconds": {"instrument:MNQ": 120},
        "covariance_model_version": "covariance-model:1",
        "factor_model_version": "factor-model:1",
        "classification_model_version": "classification-model:1",
        "as_of": "2026-08-02T01:01:00Z",
        "available_at": "2026-08-02T01:01:01Z",
    }
    payload.update(overrides)
    return build_portfolio_state_snapshot(**payload)


def _subject() -> RiskSubjectRefV1:
    return RiskSubjectRefV1(
        schemaVersion="risk-subject-ref.v1",
        subjectScope="account_portfolio",
        subjectId="account-portfolio:paper:1",
        accountId="account:paper:1",
    )


def _rule(
    rule_id: str,
    rule_type: str,
    params: dict,
    *,
    action: str = "block",
    subject_scope: str = "account_portfolio",
) -> dict:
    return {
        "schemaVersion": "portfolio-risk-rule.v1",
        "ruleId": rule_id,
        "ruleType": rule_type,
        "subjectScope": subject_scope,
        "phase": "pre_trade",
        "action": action,
        "hardConstraint": True,
        "params": params,
        "sourcePolicyId": "portfolio-risk:paper:1",
        "sourcePolicyVersion": "1",
    }


def _projection(snapshot):
    return project_worst_case_portfolio(
        projection_id="projection:risk:1", snapshot=snapshot, requested_exposures=[]
    )


def _models(**overrides):
    payload = {
        "covarianceModelVersion": "covariance-model:1",
        "factorModelVersion": "factor-model:1",
        "classificationModelVersion": "classification-model:1",
        "covarianceMatrixDecimal": {"instrument:MNQ": {"instrument:MNQ": "0.0001"}},
        "factorLoadingsDecimal": {"instrument:MNQ": {"factor:equity-beta": "0.5"}},
        "classifications": {
            "sector": {"instrument:MNQ": "sector:index"},
            "currency": {"instrument:MNQ": "currency:USD"},
        },
        "correlationClusters": {"cluster:equity-index": ["instrument:MNQ"]},
        "varQuantileDecimal": "2",
        "expectedShortfallMultiplierDecimal": "2.5",
        "asOf": "2026-08-01T00:00:00Z",
        "availableAt": "2026-08-01T00:00:01Z",
        "validThrough": "2026-08-03T00:00:00Z",
    }
    payload.update(overrides)
    return build_portfolio_risk_model_inputs(**payload)


def _evaluate(rules: list[dict], *, models=None, snapshot=None):
    snapshot = snapshot or _snapshot()
    policy = build_portfolio_risk_policy(
        policy_id="portfolio-risk:paper:1", version="1", rules=rules
    )
    return evaluate_portfolio_risk_shadow(
        evaluation_id="risk-evaluation:1",
        snapshot=snapshot,
        projection=_projection(snapshot),
        policy=policy,
        subject=_subject(),
        phase="pre_trade",
        model_inputs=models,
    )


def test_scalar_shadow_rules_are_deterministic_and_never_enforced() -> None:
    rules = [
        _rule("rule:gross", "max_gross_exposure", {"limitDecimal": "30000"}),
        _rule("rule:net", "max_net_exposure", {"limitDecimal": "50000"}),
        _rule("rule:margin", "max_margin_usage", {"limitRatioDecimal": "0.02"}),
        _rule("rule:leverage", "max_leverage", {"limitRatioDecimal": "0.5"}),
        _rule(
            "rule:working",
            "max_working_order_exposure",
            {"limitDecimal": "1000"},
        ),
        _rule(
            "rule:asset",
            "max_asset_concentration",
            {"limitRatioDecimal": "0.8", "instrumentId": "instrument:MNQ"},
            action="mitigate",
        ),
    ]
    result = _evaluate(rules)
    reordered = _evaluate(list(reversed(rules)))

    assert result.shadow is True
    assert result.enforced is False
    assert result.overall_outcome == "BLOCK"
    assert [(item.rule_id, item.breached) for item in result.decisions] == [
        ("rule:asset", True),
        ("rule:gross", True),
        ("rule:leverage", False),
        ("rule:margin", False),
        ("rule:net", False),
        ("rule:working", False),
    ]
    assert reordered.evaluation_hash == result.evaluation_hash


def test_versioned_correlation_factor_var_es_and_classification_metrics() -> None:
    rules = [
        _rule(
            "rule:cluster",
            "max_correlated_exposure",
            {"limitDecimal": "35000", "clusterId": "cluster:equity-index"},
        ),
        _rule(
            "rule:factor",
            "max_factor_exposure",
            {"limitDecimal": "25000", "factorId": "factor:equity-beta"},
        ),
        _rule("rule:var", "portfolio_var_limit", {"limitDecimal": "700"}),
        _rule("rule:es", "portfolio_es_limit", {"limitDecimal": "1200"}),
        _rule(
            "rule:sector",
            "max_sector_concentration",
            {"limitRatioDecimal": "0.9", "sectorId": "sector:index"},
        ),
        _rule(
            "rule:currency",
            "max_currency_concentration",
            {"limitRatioDecimal": "1", "currencyId": "currency:USD"},
        ),
    ]
    result = _evaluate(rules, models=_models())
    metrics = {(item.metric_type, item.dimension_id): item.value_decimal for item in result.metrics}

    assert metrics[("correlated_exposure", "cluster:equity-index")] == "40000"
    assert metrics[("factor_exposure", "factor:equity-beta")] == "20000"
    assert metrics[("portfolio_var", None)] == "800"
    assert metrics[("portfolio_es", None)] == "1000"
    assert metrics[("sector_concentration", "sector:index")] == "1"
    assert result.overall_outcome == "BLOCK"
    assert {item.rule_id for item in result.decisions if item.breached} == {
        "rule:cluster",
        "rule:sector",
        "rule:var",
    }


def test_model_rules_fail_closed_on_missing_stale_or_version_drift() -> None:
    rule = _rule("rule:var", "portfolio_var_limit", {"limitDecimal": "1000"})
    with pytest.raises(ValueError, match="requires hashed model inputs"):
        _evaluate([rule])

    with pytest.raises(ValueError, match="model version does not match snapshot"):
        _evaluate([rule], models=_models(covarianceModelVersion="covariance-model:2"))

    with pytest.raises(ValueError, match="model is stale"):
        _evaluate([rule], models=_models(validThrough="2026-08-02T00:00:00Z"))


def test_inactive_subject_rules_do_not_affect_account_evaluation() -> None:
    result = _evaluate(
        [
            _rule(
                "rule:strategy-only",
                "unsupported_strategy_metric",
                {},
                subject_scope="strategy_portfolio",
            )
        ]
    )
    assert result.decisions == []
    assert result.overall_outcome == "ALLOW"


def test_model_and_evaluation_hashes_reject_drift_and_binary_float() -> None:
    model = _models()
    payload = deepcopy(model.model_dump(mode="json", by_alias=True))
    payload["varQuantileDecimal"] = "3"
    with pytest.raises(ValueError, match="contentHash"):
        PortfolioRiskModelInputsV1.model_validate(payload)

    with pytest.raises(ValueError, match="float"):
        _models(covarianceMatrixDecimal={"instrument:MNQ": {"instrument:MNQ": 0.0001}})

    with pytest.raises(ValueError, match="positive semidefinite"):
        _models(
            covarianceMatrixDecimal={
                "instrument:MES": {
                    "instrument:MES": "1",
                    "instrument:MNQ": "2",
                },
                "instrument:MNQ": {
                    "instrument:MES": "2",
                    "instrument:MNQ": "1",
                },
            }
        )

    evaluation = _evaluate(
        [_rule("rule:gross", "max_gross_exposure", {"limitDecimal": "50000"})]
    )
    evaluation_payload = evaluation.model_dump(mode="json", by_alias=True)
    evaluation_payload["overallOutcome"] = "HALT"
    with pytest.raises(ValueError, match="evaluationHash"):
        PortfolioRiskEvaluationV1.model_validate(evaluation_payload)
