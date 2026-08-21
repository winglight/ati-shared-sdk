from __future__ import annotations

import asyncio

from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)
from ati_shared_sdk.common.workflow_runtime.builtin_nodes import (
    FeatureMultiAssetAlignNode,
    FeatureRollingStatisticsNode,
    FeatureSyntheticSpreadNode,
)
from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowNode,
)


def _frame(rows: list[dict[str, str]]) -> dict[str, object]:
    return {"type": "feature_set", "data": {"featureRows": rows}}


def test_multi_asset_node_registry_exposes_machine_exact_generation_schema() -> None:
    align = FeatureMultiAssetAlignNode.DEFINITION.config_schema
    spread = FeatureSyntheticSpreadNode.DEFINITION.config_schema
    statistics = FeatureRollingStatisticsNode.DEFINITION.config_schema

    assert align["additionalProperties"] is False
    assert align["properties"]["version"]["const"] == "feature_multi_asset_align.v1"
    leg = spread["properties"]["legs"]["items"]
    assert leg["additionalProperties"] is False
    assert leg["required"] == ["inputAlias", "priceField", "weightDecimal"]
    assert leg["properties"]["weightDecimal"]["type"] == "string"
    assert statistics["additionalProperties"] is False
    assert "zScoreDecimal" in statistics["description"]


def test_pair_analytics_workflow_validates_decimal_weights_and_fixed_zscore_output() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-pair-analytics",
        name="ES VX spread analytics",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="align",
                type="feature.multi_asset_align",
                title="Align legs",
                config={
                    "version": "feature_multi_asset_align.v1",
                    "anchorInput": "es",
                    "direction": "backward",
                    "eventTimeField": "eventTime",
                    "availableAtField": "availableAt",
                    "freshnessLimitSeconds": {"vx": "300"},
                    "onMissing": "drop",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="spread",
                type="feature.synthetic_spread",
                title="Synthetic spread",
                config={
                    "version": "feature_synthetic_spread.v1",
                    "legs": [
                        {"inputAlias": "es", "priceField": "close", "weightDecimal": "1"},
                        {"inputAlias": "vx", "priceField": "close", "weightDecimal": "-0.3906"},
                    ],
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="statistics",
                type="feature.rolling_statistics",
                title="Rolling statistics",
                config={
                    "version": "feature_rolling_statistics.v1",
                    "valueField": "spreadDecimal",
                    "window": 60,
                    "minimumPeriods": 20,
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Spread decision",
                config={
                    "version": "signal_rule_engine.dsl.v1",
                    "direction": "long_only",
                    "combine": "all",
                    "entryRules": [
                        {
                            "id": "spread-below-minus-one",
                            "side": "long",
                            "left": {"type": "feature", "ref": "zScoreDecimal"},
                            "operator": "lt",
                            "right": {"type": "constant", "value": -1},
                        }
                    ],
                    "exitRules": [],
                },
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="align", toNodeId="spread", toInputKey="aligned", fromPath="$"
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="spread", toNodeId="statistics", toInputKey="features", fromPath="$"
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="statistics", toNodeId="decision", toInputKey="features", fromPath="$"
            ),
        ],
        outputNodeId="decision",
    )

    issue_codes = {issue.code for issue in StrategyStudioWorkflowEngine().validate(workflow)}

    assert "multi_asset_decimal_invalid" not in issue_codes
    assert "signal_rule_dsl_unknown_feature" not in issue_codes


def test_u2b_workflow_nodes_share_causal_decimal_pipeline() -> None:
    async def run_pipeline() -> tuple[object, object, object]:
        engine = StrategyStudioWorkflowEngine()
        align = await engine.debug_node(
            node_type="feature.multi_asset_align",
            config={
                "version": "feature_multi_asset_align.v1",
                "anchorInput": "mnq",
                "direction": "backward",
                "eventTimeField": "eventTime",
                "availableAtField": "availableAt",
                "freshnessLimitSeconds": {"mes": "300"},
                "onMissing": "error",
            },
            resolved_inputs={
                "framesByAlias": {
                    "mnq": _frame(
                        [
                            {"eventTime": "2026-08-02T00:05:00Z", "availableAt": "2026-08-02T00:05:01Z", "close": "100"},
                            {"eventTime": "2026-08-02T00:10:00Z", "availableAt": "2026-08-02T00:10:01Z", "close": "102"},
                        ]
                    ),
                    "mes": _frame(
                        [
                            {"eventTime": "2026-08-02T00:04:00Z", "availableAt": "2026-08-02T00:04:01Z", "close": "49"},
                            {"eventTime": "2026-08-02T00:09:00Z", "availableAt": "2026-08-02T00:09:01Z", "close": "50"},
                        ]
                    ),
                }
            },
        )
        spread = await engine.debug_node(
            node_type="feature.synthetic_spread",
            config={
                "version": "feature_synthetic_spread.v1",
                "legs": [
                    {"inputAlias": "mnq", "priceField": "close", "weightDecimal": "1"},
                    {"inputAlias": "mes", "priceField": "close", "weightDecimal": "-2"},
                ],
            },
            resolved_inputs={"aligned": align.output},
        )
        statistics = await engine.debug_node(
            node_type="feature.rolling_statistics",
            config={
                "version": "feature_rolling_statistics.v1",
                "valueField": "spreadDecimal",
                "window": 2,
                "minimumPeriods": 2,
            },
            resolved_inputs={"features": spread.output},
        )
        return align, spread, statistics

    align, spread, statistics = asyncio.run(run_pipeline())

    assert align.status == "completed"
    assert align.output["meta"]["inputAliases"] == ["mes", "mnq"]
    assert [row["spreadDecimal"] for row in spread.output["data"]["featureRows"]] == ["2", "2"]
    assert statistics.output["data"]["latest"]["rollingMeanDecimal"] == "2"
    assert statistics.output["data"]["latest"]["zScoreDecimal"] is None


def test_rolling_statistics_node_accepts_indicator_ratio_float_after_warmup() -> None:
    async def run_node() -> object:
        rows = [
            {
                "timestamp": f"2026-08-{1 + index // 24:02d}T{index % 24:02d}:00:00Z",
                "spreadRatioDecimal": None if index < 49 else 1.0 + (index / 10_000),
            }
            for index in range(250)
        ]
        return await StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.rolling_statistics",
            config={
                "version": "feature_rolling_statistics.v1",
                "valueField": "spreadRatioDecimal",
                "window": 200,
                "minimumPeriods": 200,
            },
            resolved_inputs={"features": _frame(rows)},
        )

    statistics = asyncio.run(run_node())

    assert statistics.status == "completed"
    feature_rows = statistics.output["data"]["featureRows"]
    assert feature_rows[0]["rollingMeanDecimal"] is None
    assert feature_rows[48]["zScoreDecimal"] is None
    assert feature_rows[-1]["rollingWindowCount"] == 200
    assert feature_rows[-1]["zScoreDecimal"] is not None
