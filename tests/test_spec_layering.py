from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.spec_layering import (
    SpecOwnershipMigrationPreviewV1,
    compare_spec_layering_previews,
    compile_spec_ownership_migration_preview,
)
from ati_shared_sdk.common.schemas.strategy_spec import StrategySpecDocument, StrategySpecMetadata


def _legacy_input() -> dict[str, object]:
    return {
        "schemaVersion": "workflow-spec-layering-input.v1",
        "workflowId": "workflow:u4:001",
        "workflowVersion": 2,
        "layeringMode": "legacy_v2",
        "riskSpec": {
            "schemaVersion": "risk-spec.v2",
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "daily-trade-limit:1",
                        "type": "daily_trade_limit",
                        "params": {"maxTrades": 4},
                    }
                ],
                "order": [
                    {
                        "ruleId": "max-notional:1",
                        "type": "max_notional",
                        "params": {"maxNotionalDecimal": "100000"},
                    }
                ],
            },
        },
        "riskMigrationSelections": [
            {
                "sourcePath": "riskSpec.rules.order[0]",
                "subjectScope": "asset",
                "phase": "pre_trade",
            }
        ],
        "eeSpec": {
            "schemaVersion": "ee-spec.v2",
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard-stop:1",
                            "type": "hardStop",
                            "params": {
                                "mode": "fixed_points",
                                "distance": {"points": 12.5},
                                "retry": {"maxAttempts": 2},
                            },
                        }
                    ],
                    "state": [
                        {
                            "ruleId": "session-close:1",
                            "type": "sessionClose",
                            "params": {"minutesBeforeClose": 5},
                        }
                    ],
                }
            },
            "legacyAssetEESpec": {"enabled": True},
        },
        "orderSpec": {
            "schemaVersion": "order-spec.v2",
            "entry": {"orderType": "limit", "timeInForce": "DAY"},
            "authority": {
                "allowLive": False,
                "requireHumanApproval": True,
                "requiredCapabilities": ["paper_order_submit"],
            },
            "exitProtection": {"retry": {"maxAttempts": 2}},
        },
        "simulationSpec": {
            "schemaVersion": "simulation-spec.v2",
            "profileId": "validation:baseline:1",
            "fillModel": {"kind": "next_bar"},
            "runtime": {"orderFlowGate": "block"},
            "costStress": {"multipliers": [1, 1.5]},
        },
    }


def test_legacy_preview_assigns_every_field_family_to_one_owner() -> None:
    preview = compile_spec_ownership_migration_preview(_legacy_input())

    assert preview.status == "READY"
    assert preview.authority_mode == "legacy_authoritative_compiler_shadow"
    assert preview.verify_preview_hash() is True
    by_path = {item.source_path: item for item in preview.assignments}
    assert by_path["orderSpec.authority.allowLive"].target_owner == (
        "account_execution_policy"
    )
    assert by_path["orderSpec.entry.orderType"].target_owner == (
        "strategy_execution_preference"
    )
    assert by_path["simulationSpec.fillModel.kind"].target_owner == (
        "simulation_environment_profile"
    )
    assert by_path["simulationSpec.runtime.orderFlowGate"].target_owner == (
        "execution_quality_policy"
    )
    assert by_path["riskSpec.rules.order[0]"].target_owner == "asset_risk_policy"
    assert by_path["eeSpec.legacyAssetEESpec"].disposition == "read_only_compatibility"
    assert by_path[
        "eeSpec.strategyEESpec.layers.state[0].type"
    ].target_owner == "asset_exit_policy"
    assert by_path[
        "eeSpec.strategyEESpec.layers.risk[0].params.retry.maxAttempts"
    ].target_owner == "account_execution_policy"
    assert preview.strategy_projection.exit_lifecycle.rules[0].trigger_params == {
        "distance": {"points": "12.5"},
        "mode": "fixed_points",
    }


def test_empty_optional_legacy_specs_do_not_create_unknown_root_fields() -> None:
    payload = _legacy_input()
    payload["orderSpec"] = {}
    payload["simulationSpec"] = {}

    preview = compile_spec_ownership_migration_preview(payload)

    assert preview.status == "READY"
    assert not any(item.source_path == "orderSpec" for item in preview.assignments)
    assert not any(item.source_path == "simulationSpec" for item in preview.assignments)


def test_unknown_legacy_field_blocks_promotion_without_guessing_owner() -> None:
    payload = _legacy_input()
    payload["orderSpec"]["vendorMagic"] = {"enabled": True}

    preview = compile_spec_ownership_migration_preview(payload)

    assert preview.status == "BLOCKED"
    assert preview.issues[0].code == "UNCLASSIFIED_ORDER_FIELD"
    assert next(
        item for item in preview.assignments if item.source_path.endswith("vendorMagic.enabled")
    ).target_owner == "unresolved"


def test_persisted_local_v2_field_families_have_deterministic_v3_owners() -> None:
    payload = _legacy_input()
    payload["riskSpec"] = {
        "schemaVersion": "risk.v2",
        "rules": {
            "account": [
                {
                    "ruleId": "daily-loss",
                    "type": "period_loss_budget",
                    "params": {"period": "trading_day", "maxLoss": 600},
                }
            ],
            "order": [
                {
                    "ruleId": "risk-budget",
                    "type": "risk_budget_position_sizing",
                    "params": {"riskBudget": 200},
                }
            ],
            "position": [
                {
                    "ruleId": "max-symbol-position",
                    "type": "max_symbol_position",
                    "params": {"maxSymbolPosition": 10},
                },
                {
                    "ruleId": "pyramiding-disabled",
                    "type": "pyramiding_disabled",
                    "params": {},
                },
            ],
        },
    }
    payload["riskMigrationSelections"] = []
    payload["orderSpec"] = {
        "type": "NON_OPTION_ORDER_SPEC",
        "defaults": {"requiresHumanReview": True},
        "entry": {"limitFormula": "bid_ask_mid"},
        "exit": {"limitFormula": "bid_ask_mid"},
    }
    payload["simulationSpec"] = {
        "profiles": [
            {
                "name": "Default Historical Replay",
                "exitModel": {"useEESpec": True},
                "orderModel": {"useOrderSpec": True},
                "riskModel": {"useRiskSpec": True},
            }
        ],
        "targets": {"targetSignalsPerDay": 4},
    }

    preview = compile_spec_ownership_migration_preview(payload)
    by_path = {item.source_path: item for item in preview.assignments}

    assert preview.status == "READY"
    assert by_path["orderSpec.defaults.requiresHumanReview"].target_owner == (
        "account_execution_policy"
    )
    assert by_path["orderSpec.entry.limitFormula"].target_owner == (
        "strategy_execution_preference"
    )
    assert by_path["simulationSpec.targets.targetSignalsPerDay"].target_owner == (
        "strategy_validation_requirements"
    )
    projected = {item.rule_id: item for item in preview.strategy_projection.risk_overlay.rules}
    assert projected["pyramiding-disabled"].subject_scope == "strategy_portfolio"
    assert any(
        issue.code == "STRATEGY_RISK_RUNTIME_SEMANTIC_REQUIRED"
        and issue.severity == "warning"
        for issue in preview.issues
    )


def test_preview_hash_is_stable_across_input_order_and_float_is_canonical() -> None:
    first = _legacy_input()
    second = deepcopy(first)
    second["orderSpec"] = dict(reversed(list(second["orderSpec"].items())))
    second["simulationSpec"] = dict(reversed(list(second["simulationSpec"].items())))

    left = compile_spec_ownership_migration_preview(first)
    right = compile_spec_ownership_migration_preview(second)

    assert left.preview_hash == right.preview_hash


def test_strategy_v3_contracts_reject_legacy_cross_layer_fields() -> None:
    payload = {
        "schemaVersion": "workflow-spec-layering-input.v1",
        "workflowId": "workflow:u4:003",
        "workflowVersion": 3,
        "layeringMode": "strategy_v3",
        "riskSpec": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
        "eeSpec": {
            "schemaVersion": "strategy-exit-lifecycle.v3",
            "rules": [],
            "legacyAssetEESpec": {"enabled": True},
        },
        "orderSpec": {
            "schemaVersion": "strategy-execution-preference.v3",
            "preferences": [],
        },
        "simulationSpec": {
            "schemaVersion": "strategy-validation-requirements.v3",
            "requirements": [],
        },
    }

    with pytest.raises(ValidationError, match="legacyAssetEESpec"):
        compile_spec_ownership_migration_preview(payload)


def test_strategy_v3_native_fields_have_explicit_authoritative_owners() -> None:
    preview = compile_spec_ownership_migration_preview(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": "workflow:u4:004",
            "workflowVersion": 3,
            "layeringMode": "strategy_v3",
            "riskSpec": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
            "eeSpec": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": []},
            "orderSpec": {
                "schemaVersion": "strategy-execution-preference.v3",
                "preferences": [],
            },
            "simulationSpec": {
                "schemaVersion": "strategy-validation-requirements.v3",
                "requirements": [],
            },
        }
    )

    assert preview.status == "READY"
    assert preview.authority_mode == "new_authoritative_legacy_shadow"
    assert preview.assignments
    assert {item.target_owner for item in preview.assignments} >= {
        "strategy_risk_overlay",
        "strategy_exit_lifecycle",
        "strategy_execution_preference",
        "strategy_validation_requirements",
    }


def test_declared_preview_hash_is_drift_protected() -> None:
    preview = compile_spec_ownership_migration_preview(_legacy_input())
    payload = preview.model_dump(by_alias=True, mode="json")
    payload["assignments"][0]["reason"] = "changed"

    with pytest.raises(ValidationError, match="previewHash does not match"):
        SpecOwnershipMigrationPreviewV1.model_validate(payload)


def test_legacy_and_strategy_v3_projection_parity_is_exact_and_policy_bound() -> None:
    legacy = compile_spec_ownership_migration_preview(_legacy_input())
    projection = legacy.strategy_projection.model_dump(by_alias=True, mode="json")
    new = compile_spec_ownership_migration_preview(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": legacy.workflow_id,
            "workflowVersion": 3,
            "layeringMode": "strategy_v3",
            "riskSpec": projection["riskOverlay"],
            "eeSpec": projection["exitLifecycle"],
            "orderSpec": projection["executionPreference"],
            "simulationSpec": projection["validationRequirements"],
        }
    )

    artifact = compare_spec_layering_previews(
        artifact_id="spec-layering-parity:workflow-u4:1",
        legacy_preview=legacy,
        strategy_v3_preview=new,
        effective_policy_types=legacy.required_policy_types,
    )

    assert artifact.status == "PARITY"
    assert artifact.differences == []
    assert artifact.artifact_hash == artifact.compute_artifact_hash()


def test_spec_layering_parity_blocks_when_moved_policy_is_not_bound() -> None:
    legacy = compile_spec_ownership_migration_preview(_legacy_input())
    projection = legacy.strategy_projection.model_dump(by_alias=True, mode="json")
    new = compile_spec_ownership_migration_preview(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": legacy.workflow_id,
            "workflowVersion": 3,
            "layeringMode": "strategy_v3",
            "riskSpec": projection["riskOverlay"],
            "eeSpec": projection["exitLifecycle"],
            "orderSpec": projection["executionPreference"],
            "simulationSpec": projection["validationRequirements"],
        }
    )

    artifact = compare_spec_layering_previews(
        artifact_id="spec-layering-parity:workflow-u4:2",
        legacy_preview=legacy,
        strategy_v3_preview=new,
        effective_policy_types=[],
    )

    assert artifact.status == "BLOCKED"
    assert artifact.differences == [
        "effective policy bindings missing: account_execution, asset_exit, "
        "asset_risk, execution_quality, simulation_environment, strategy_exit, "
        "strategy_risk"
    ]


def test_strategy_spec_document_round_trips_explicit_v3_projection() -> None:
    projection = compile_spec_ownership_migration_preview(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": "workflow:u4:005",
            "workflowVersion": 3,
            "layeringMode": "strategy_v3",
            "riskSpec": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
            "eeSpec": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": []},
            "orderSpec": {
                "schemaVersion": "strategy-execution-preference.v3",
                "preferences": [],
            },
            "simulationSpec": {
                "schemaVersion": "strategy-validation-requirements.v3",
                "requirements": [],
            },
        }
    ).strategy_projection

    document = StrategySpecDocument(
        metadata=StrategySpecMetadata(workflowId="workflow:u4:005", name="U4 v3"),
        specLayeringMode="strategy_v3",
        strategyV3Projection=projection.model_dump(by_alias=True, mode="json"),
    )
    rendered = document.model_dump(by_alias=True, mode="json", exclude_none=True)

    assert rendered["specLayeringMode"] == "strategy_v3"
    assert rendered["strategyV3Projection"] == projection.model_dump(
        by_alias=True, mode="json"
    )
