from ati_shared_sdk.common.runtime_plan import compile_strategy_runtime_plan
from ati_shared_sdk.common.schemas.strategy_spec import StrategySpecDocument


def test_runtime_plan_accepts_strategy_v3_projection_without_legacy_exit_shadow() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-v3-runtime-plan", "name": "V3 runtime plan"},
            "runtimeSemanticsSpec": {"schemaVersion": "runtime_semantics.v1"},
            "specLayeringMode": "strategy_v3",
            "strategyV3Projection": {
                "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
                "exitLifecycle": {
                    "schemaVersion": "strategy-exit-lifecycle.v3",
                    "rules": [
                        {
                            "ruleId": "hard_stop.fixed_points",
                            "layer": "risk",
                            "semantic": "hard_stop.fixed_points",
                            "triggerParams": {"value": 10},
                        }
                    ],
                },
                "executionPreference": {
                    "schemaVersion": "strategy-execution-preference.v3",
                    "preferences": [],
                },
                "validationRequirements": {
                    "schemaVersion": "strategy-validation-requirements.v3",
                    "requirements": [],
                },
            },
        }
    )

    assert spec.exit_engine_spec is None
    plan = compile_strategy_runtime_plan(spec)

    assert plan.normalized_spec.spec_layering_mode == "strategy_v3"
    assert plan.normalized_spec.exit_engine_spec is None
