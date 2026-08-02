from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.runtime_policy_contracts import (
    AccountExecutionPolicyV1,
    AssetExitPolicyV1,
    AssetRiskPolicyV1,
    BrokerCapabilityProfileV1,
    ExecutionQualityPolicyV1,
    SimulationEnvironmentProfileV1,
    evaluate_execution_authority,
)


def _capability(*, environments: list[str] | None = None) -> BrokerCapabilityProfileV1:
    profile = BrokerCapabilityProfileV1(
        schemaVersion="broker-capability-profile.v1",
        profileId="broker-capability:paper:1",
        version="1",
        executionTargetId="execution-target:paper:1",
        supportedEnvironments=environments or ["paper"],
        capabilityIds=["paper_order_submit", "cancel_order"],
        supportedOrderTypes=["LMT", "MKT"],
    )
    return profile.with_computed_hash()


def _execution_policy(*, allow_live: bool = False) -> AccountExecutionPolicyV1:
    policy = AccountExecutionPolicyV1(
        schemaVersion="account-execution-policy.v1",
        policyId="account-execution:paper:1",
        version="1",
        executionTargetId="execution-target:paper:1",
        allowedEnvironments=["paper", "live"] if allow_live else ["paper"],
        allowLive=allow_live,
        requireHumanApproval=True,
        requiredCapabilities=["paper_order_submit"],
        allowedOrderTypes=["LMT", "MKT"],
        maxOrderQuantityDecimal="2",
    )
    return policy.with_computed_hash()


def _authority_request(**updates: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schemaVersion": "execution-authority-request.v1",
        "environment": "paper",
        "executionTargetId": "execution-target:paper:1",
        "orderType": "LMT",
        "quantityDecimal": "1",
        "requestedCapabilities": ["cancel_order"],
        "humanApprovalId": "approval:paper-window:1",
        "killSwitchState": "CLEAR",
    }
    payload.update(updates)
    return payload


def test_paper_authority_requires_matching_target_capability_and_approval() -> None:
    decision = evaluate_execution_authority(
        _authority_request(),
        policy=_execution_policy(),
        capability_profile=_capability(),
    )

    assert decision.status == "ALLOW"
    assert decision.reason_codes == []
    assert decision.decision_hash == decision.compute_decision_hash()


def test_live_is_blocked_when_account_policy_does_not_explicitly_allow_it() -> None:
    decision = evaluate_execution_authority(
        _authority_request(environment="live"),
        policy=_execution_policy(),
        capability_profile=_capability(environments=["paper", "live"]),
    )

    assert decision.status == "BLOCK"
    assert "LIVE_NOT_ALLOWED" in decision.reason_codes
    assert "ENVIRONMENT_NOT_ALLOWED" in decision.reason_codes


@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        ({"humanApprovalId": None}, "HUMAN_APPROVAL_REQUIRED"),
        ({"killSwitchState": "TRIPPED"}, "KILL_SWITCH_TRIPPED"),
        ({"quantityDecimal": "3"}, "ORDER_QUANTITY_LIMIT_EXCEEDED"),
        ({"orderType": "STP"}, "ORDER_TYPE_NOT_ALLOWED"),
        (
            {"requestedCapabilities": ["paper_order_submit", "replace_order"]},
            "BROKER_CAPABILITY_MISSING",
        ),
    ],
)
def test_execution_authority_fails_closed(updates: dict[str, object], reason: str) -> None:
    decision = evaluate_execution_authority(
        _authority_request(**updates),
        policy=_execution_policy(),
        capability_profile=_capability(),
    )

    assert decision.status == "BLOCK"
    assert reason in decision.reason_codes


def test_execution_authority_rejects_unhashed_policy_inputs() -> None:
    unhashed = AccountExecutionPolicyV1.model_validate(
        _execution_policy().model_dump(by_alias=True, mode="json", exclude={"content_hash"})
    )

    with pytest.raises(ValueError, match="hash-valid policies"):
        evaluate_execution_authority(
            _authority_request(),
            policy=unhashed,
            capability_profile=_capability(),
        )


def test_simulation_model_and_runtime_orderflow_gate_are_distinct_contracts() -> None:
    simulation = SimulationEnvironmentProfileV1(
        schemaVersion="simulation-environment-profile.v1",
        profileId="simulation-environment:baseline:1",
        version="1",
        fillModelId="fill-model:next-bar:1",
        costModelId="cost-model:fees:1",
        latencyModelId="latency-model:fixed:1",
        calibrationAssetIds=["future:MNQ:202609:CME"],
    ).with_computed_hash()
    quality = ExecutionQualityPolicyV1(
        schemaVersion="execution-quality-policy.v1",
        policyId="execution-quality:paper:1",
        version="1",
        enforcementMode="block",
        runtimeOrderflowGateEnabled=True,
        minFillProbabilityDecimal="0.7",
        maxLossProbabilityDecimal="0.2",
        maxSlippageTicksDecimal="2",
        maxStaleQuoteAgeSeconds=5,
    ).with_computed_hash()

    assert simulation.verify_content_hash() is True
    assert quality.verify_content_hash() is True
    with pytest.raises(ValidationError, match="fillModelId"):
        ExecutionQualityPolicyV1.model_validate(
            {
                **quality.model_dump(by_alias=True, mode="json", exclude={"content_hash"}),
                "fillModelId": "must-not-live-here",
            }
        )


def test_asset_risk_policy_rejects_account_scoped_rule() -> None:
    rule = {
        "schemaVersion": "portfolio-risk-rule.v1",
        "ruleId": "max-margin:1",
        "ruleType": "max_margin_usage",
        "subjectScope": "account_portfolio",
        "phase": "continuous",
        "action": "block",
        "hardConstraint": True,
        "params": {"maxRatioDecimal": "0.5"},
        "sourcePolicyId": "asset-risk:mnq:1",
        "sourcePolicyVersion": "1",
    }

    with pytest.raises(ValidationError, match="subjectScope=asset"):
        AssetRiskPolicyV1(
            schemaVersion="asset-risk-policy.v1",
            policyId="asset-risk:mnq:1",
            version="1",
            instrumentIds=["future:MNQ:202609:CME"],
            rules=[rule],
        )


def test_asset_exit_policy_accepts_only_asset_lifecycle_semantics() -> None:
    valid = AssetExitPolicyV1(
        schemaVersion="asset-exit-policy.v1",
        policyId="asset-exit:mnq:1",
        version="1",
        rules=[
            {
                "ruleId": "session-close:1",
                "semantic": "session_close.flatten",
                "instrumentIds": ["future:MNQ:202609:CME"],
                "triggerParams": {"minutesBeforeClose": 5},
                "accountExecutionPolicyId": "account-execution:paper:1",
            }
        ],
    ).with_computed_hash()
    assert valid.verify_content_hash() is True

    invalid = deepcopy(valid.model_dump(by_alias=True, mode="json"))
    invalid.pop("contentHash")
    invalid["rules"][0]["semantic"] = "take_profit.rr"
    with pytest.raises(ValidationError, match="session/roll/stale/emergency"):
        AssetExitPolicyV1.model_validate(invalid)


def test_policy_decimal_fields_reject_binary_float() -> None:
    payload = _execution_policy().model_dump(by_alias=True, mode="json")
    payload.pop("contentHash")
    payload["maxOrderQuantityDecimal"] = 2.0

    with pytest.raises(ValidationError, match="binary floats"):
        AccountExecutionPolicyV1.model_validate(payload)
