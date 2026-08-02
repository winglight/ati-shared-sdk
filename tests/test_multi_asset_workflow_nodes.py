from __future__ import annotations

import asyncio

from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


def _frame(rows: list[dict[str, str]]) -> dict[str, object]:
    return {"type": "feature_set", "data": {"featureRows": rows}}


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
