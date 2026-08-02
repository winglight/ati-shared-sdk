from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.portfolio_risk import (
    PortfolioRiskPolicyV1,
    RiskSubjectRefV1,
    build_portfolio_risk_policy,
    migrate_legacy_runtime_risk_rule,
)


def _rule(rule_id: str, *, subject: str = "account_portfolio", phase: str = "continuous") -> dict:
    return {
        "schemaVersion": "portfolio-risk-rule.v1",
        "ruleId": rule_id,
        "ruleType": "max_margin_usage",
        "subjectScope": subject,
        "phase": phase,
        "action": "block",
        "hardConstraint": True,
        "params": {"maxRatioDecimal": "0.5"},
        "sourcePolicyId": "portfolio-risk:paper:1",
        "sourcePolicyVersion": "1",
    }


def test_risk_subject_requires_scope_specific_identity() -> None:
    with pytest.raises(ValueError, match="account_id, deployment_id, position_group_id"):
        RiskSubjectRefV1(
            schemaVersion="risk-subject-ref.v1",
            subjectScope="position_group",
            subjectId="position-group:pairs:1",
        )

    subject = RiskSubjectRefV1(
        schemaVersion="risk-subject-ref.v1",
        subjectScope="position_group",
        subjectId="position-group:pairs:1",
        accountId="account:paper:1",
        deploymentId="deployment:pairs:1",
        positionGroupId="position-group:pairs:1",
    )
    assert subject.position_group_id == "position-group:pairs:1"

    with pytest.raises(ValueError, match="system.*must not carry"):
        RiskSubjectRefV1(
            schemaVersion="risk-subject-ref.v1",
            subjectScope="system",
            subjectId="system:global",
            accountId="account:paper:1",
        )


def test_unambiguous_legacy_rule_migrates_with_trace() -> None:
    migration = migrate_legacy_runtime_risk_rule(
        {
            "ruleId": "daily-trade-limit:1",
            "type": "daily_trade_limit",
            "scope": "preEntry",
            "params": {"maxTrades": 5},
        },
        source_policy_id="portfolio-risk:paper:1",
        source_policy_version="1",
    )
    assert migration.selected_subject_scope == "strategy_portfolio"
    assert migration.selected_phase == "pre_trade"
    assert migration.migrated_rule.params == {"maxTrades": 5}


def test_ambiguous_legacy_rule_requires_explicit_subject_and_phase() -> None:
    legacy = {
        "ruleId": "max-notional:1",
        "type": "max_notional",
        "scope": "order",
        "params": {"maxNotionalDecimal": "100000"},
    }
    with pytest.raises(ValueError, match="explicit subjectScope"):
        migrate_legacy_runtime_risk_rule(
            legacy,
            source_policy_id="portfolio-risk:paper:1",
            source_policy_version="1",
        )

    migration = migrate_legacy_runtime_risk_rule(
        legacy,
        source_policy_id="portfolio-risk:paper:1",
        source_policy_version="1",
        subject_scope="asset",
        phase="pre_trade",
    )
    assert migration.candidate_subject_scopes == ["order_intent", "asset"]
    assert migration.selected_subject_scope == "asset"


def test_global_halt_cannot_be_silently_downgraded_to_strategy_scope() -> None:
    legacy = {
        "ruleId": "global-halt:1",
        "type": "global_halt",
        "scope": "account",
    }
    with pytest.raises(ValueError, match="explicit subjectScope"):
        migrate_legacy_runtime_risk_rule(
            legacy,
            source_policy_id="portfolio-risk:paper:1",
            source_policy_version="1",
        )
    with pytest.raises(ValueError, match="not a candidate"):
        migrate_legacy_runtime_risk_rule(
            legacy,
            source_policy_id="portfolio-risk:paper:1",
            source_policy_version="1",
            subject_scope="strategy_portfolio",
            phase="continuous",
        )


def test_legacy_type_scope_pair_is_checked_against_frozen_registry() -> None:
    with pytest.raises(ValueError, match="does not support scope"):
        migrate_legacy_runtime_risk_rule(
            {
                "ruleId": "bad:1",
                "type": "daily_trade_limit",
                "scope": "account",
            },
            source_policy_id="portfolio-risk:paper:1",
            source_policy_version="1",
        )


def test_policy_hash_is_rule_order_independent_and_drift_protected() -> None:
    first = build_portfolio_risk_policy(
        policy_id="portfolio-risk:paper:1",
        version="1",
        rules=[_rule("rule:b"), _rule("rule:a", phase="pre_trade")],
    )
    second = build_portfolio_risk_policy(
        policy_id="portfolio-risk:paper:1",
        version="1",
        rules=[_rule("rule:a", phase="pre_trade"), _rule("rule:b")],
    )
    assert first.content_hash == second.content_hash

    drifted = deepcopy(first.model_dump(mode="json", by_alias=True))
    drifted["rules"][0]["params"]["maxRatioDecimal"] = "0.7"
    with pytest.raises(ValueError, match="contentHash"):
        PortfolioRiskPolicyV1.model_validate(drifted)


def test_rule_params_reject_binary_float() -> None:
    rule = _rule("rule:float")
    rule["params"] = {"maxRatio": 0.5}
    with pytest.raises(ValueError, match="floats"):
        build_portfolio_risk_policy(
            policy_id="portfolio-risk:paper:1",
            version="1",
            rules=[rule],
        )


def test_hard_constraint_cannot_be_observational_allow_or_degrade() -> None:
    rule = _rule("rule:hard-degrade")
    rule["action"] = "degrade"
    with pytest.raises(ValueError, match="hard portfolio risk constraint"):
        build_portfolio_risk_policy(
            policy_id="portfolio-risk:paper:1",
            version="1",
            rules=[rule],
        )
