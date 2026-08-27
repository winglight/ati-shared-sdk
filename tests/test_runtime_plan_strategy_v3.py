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


def test_runtime_plan_registers_fixed_rolling_statistics_outputs() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-spread-runtime-plan", "name": "Spread runtime plan"},
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "spread",
                        "type": "feature.synthetic_spread",
                        "title": "Spread",
                        "config": {"version": "feature_synthetic_spread.v1"},
                    },
                    {
                        "nodeId": "stats",
                        "type": "feature.rolling_statistics",
                        "title": "Statistics",
                        "config": {"version": "feature_rolling_statistics.v1"},
                    },
                    {
                        "nodeId": "signal",
                        "type": "decision.signal_rule_engine",
                        "title": "Signal",
                        "config": {
                            "version": "signal_rule_engine.dsl.v2",
                            "direction": "long_only",
                            "combine": "all",
                            "entryRules": [
                                {
                                    "id": "variance_positive",
                                    "left": {"type": "feature", "ref": "rollingStdDevDecimal"},
                                    "operator": "gt",
                                    "right": {"type": "constant", "value": 0},
                                },
                                {
                                    "id": "below_mean",
                                    "left": {"type": "feature", "ref": "zScoreDecimal"},
                                    "operator": "lt",
                                    "right": {"type": "constant", "value": -1},
                                },
                            ],
                            "exitRules": [],
                        },
                    },
                ],
                "edges": [],
                "outputNodeId": "signal",
            },
        }
    )

    plan = compile_strategy_runtime_plan(spec)

    assert {"spreadDecimal", "rollingStdDevDecimal", "zScoreDecimal"} <= plan.feature_catalog
    assert set(plan.compiled_signal_rules) == {"signal"}


def test_runtime_plan_compiles_feature_composition_with_shared_contracts() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-feature-composition", "name": "Feature composition"},
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "merge",
                        "type": "feature.row_merge",
                        "title": "Merge",
                        "config": {
                            "version": "row_merge.v1",
                            "primaryInputAlias": "profile",
                            "joinKeys": ["symbol", "timestamp"],
                            "inputs": [
                                {"inputAlias": "profile", "select": [{"field": "vah"}, {"field": "val"}]},
                                {"inputAlias": "indicators", "select": [{"field": "atr14"}]},
                            ],
                            "collisionPolicy": "error",
                            "missingRowPolicy": "error",
                        },
                    },
                    {
                        "nodeId": "transform",
                        "type": "feature.computation_transform",
                        "title": "Transform",
                        "config": {
                            "version": "computation_transform.v1",
                            "computations": [
                                {
                                    "id": "normalized_width",
                                    "kind": "formula",
                                    "implementation": {"name": "feature_formula", "version": "2.0.0"},
                                    "inputs": {
                                        "vah": {"type": "series", "ref": "source.vah"},
                                        "val": {"type": "series", "ref": "source.val"},
                                        "atr": {"type": "series", "ref": "source.atr14"},
                                    },
                                    "parameters": {
                                        "language": "feature_formula.v2",
                                        "expression": "(input.vah - input.val) / input.atr",
                                    },
                                    "condition": {"type": "always"},
                                    "outputs": {"value": "valueWidthNormalized"},
                                }
                            ],
                        },
                    },
                    {
                        "nodeId": "signal",
                        "type": "decision.signal_rule_engine",
                        "title": "Signal",
                        "config": {
                            "version": "signal_rule_engine.dsl.v2",
                            "direction": "long_only",
                            "combine": "all",
                            "entryRules": [
                                {
                                    "id": "width",
                                    "left": {"type": "feature", "ref": "valueWidthNormalized"},
                                    "operator": "gte",
                                    "right": {"type": "constant", "value": 1},
                                }
                            ],
                            "exitRules": [],
                        },
                    },
                ],
                "edges": [],
                "outputNodeId": "signal",
            },
        }
    )
    capabilities = {
        "feature.row_merge@row_merge.v1",
        "feature.computation_transform@computation_transform.v1",
        "decision.signal_rule_engine@signal_rule_engine.dsl.v2",
    }

    plan = compile_strategy_runtime_plan(spec, capabilities=capabilities)

    assert plan.capability_requirements == frozenset(capabilities)
    assert {"vah", "val", "atr14", "valueWidthNormalized"} <= plan.feature_catalog
    assert set(plan.compiled_signal_rules) == {"signal"}
