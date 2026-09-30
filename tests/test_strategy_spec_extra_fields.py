from __future__ import annotations

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.schemas.strategy_spec import StrategySpecDocument
from ati_shared_sdk.common.spec_layering import WorkflowSpecLayeringInputV1


def test_retired_order_and_simulation_fields_are_ignored() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "legacy", "name": "Legacy"},
            "orderSpec": {"orderSpecId": "old"},
            "simulationSpec": {"defaultProfileId": "old"},
            "runtimeSemanticsSpec": {"orderOwner": "order_spec"},
            "unknownFutureField": {"enabled": True},
        }
    )
    serialized = spec.model_dump(by_alias=True)
    assert "orderSpec" not in serialized
    assert "simulationSpec" not in serialized
    assert "unknownFutureField" not in serialized
    assert "orderOwner" not in serialized["runtimeSemanticsSpec"]


def test_layering_input_ignores_retired_order_and_simulation_specs() -> None:
    layering = WorkflowSpecLayeringInputV1.model_validate(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": "legacy",
            "workflowVersion": 1,
            "layeringMode": "legacy_v2",
            "orderSpec": {"old": True},
            "simulationSpec": {"old": True},
        }
    )
    serialized = layering.model_dump(by_alias=True)
    assert "orderSpec" not in serialized
    assert "simulationSpec" not in serialized


def test_v3_projection_ignores_retired_execution_and_validation_metadata() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "legacy-v3", "name": "Legacy V3"},
            "specLayeringMode": "strategy_v3",
            "strategyV3Projection": {
                "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
                "exitLifecycle": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": []},
                "executionPreference": {"preferences": []},
                "validationRequirements": {"requirements": []},
            },
        }
    )
    projection = spec.model_dump(by_alias=True)["strategyV3Projection"]
    assert "executionPreference" not in projection
    assert "validationRequirements" not in projection


def test_extra_field_tolerance_does_not_disable_exit_rule_conflict_validation() -> None:
    with pytest.raises(ValidationError, match="only one main protection rule"):
        StrategySpecDocument.model_validate(
            {
                "metadata": {"workflowId": "conflict", "name": "Conflict"},
                "specLayeringMode": "strategy_v3",
                "strategyV3Projection": {
                    "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
                    "exitLifecycle": {
                        "schemaVersion": "strategy-exit-lifecycle.v3",
                        "rules": [
                            {"ruleId": "trailing", "layer": "profit", "semantic": "trailing_stop.atr"},
                            {"ruleId": "giveback", "layer": "profit", "semantic": "profit_giveback.percent"},
                        ],
                    },
                    "executionPreference": {"preferences": []},
                },
            }
        )

