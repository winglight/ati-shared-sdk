from __future__ import annotations

from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_payload_timeframes


def test_explicit_primary_is_not_replaced_by_market_node_edit() -> None:
    workflow = {
        "executionProfile": {
            "timeframe": "1m",
            "subscriptionTargets": [
                {
                    "subscriptionId": "bars:MNQ:1m",
                    "symbol": "MNQ",
                    "stream": "bars",
                    "timeframe": "1m",
                }
            ],
        },
        "universeSpec": {"primaryTimeframe": "1m"},
        "dataSubscriptionSpec": {
            "subscriptions": [
                {
                    "subscriptionId": "bars:MNQ:1m",
                    "symbol": "MNQ",
                    "stream": "bars",
                    "timeframe": "1m",
                }
            ]
        },
        "nodes": [
            {
                "type": "source.market_bars",
                "config": {"symbol": "MNQ", "timeframe": "5m"},
            }
        ],
    }

    assert normalize_workflow_payload_timeframes(workflow) == "1m"
    assert workflow["executionProfile"]["timeframe"] == "1m"
    assert workflow["universeSpec"]["primaryTimeframe"] == "1m"
    assert workflow["executionProfile"]["subscriptionTargets"][0]["timeframe"] == "1m"
    assert workflow["dataSubscriptionSpec"]["subscriptions"][0] == {
        "subscriptionId": "bars:MNQ:1m",
        "symbol": "MNQ",
        "stream": "bars",
        "timeframe": "1m",
    }


def test_explicit_primary_is_preserved_with_smaller_detail_timeframe() -> None:
    workflow = {
        "executionProfile": {"timeframe": "1h"},
        "universeSpec": {"primaryTimeframe": "1h"},
        "dataSubscriptionSpec": {
            "subscriptions": [
                {"subscriptionId": "bars:MNQ:5m", "symbol": "MNQ", "stream": "bars", "timeframe": "5m"},
                {"subscriptionId": "bars:MNQ:1h", "symbol": "MNQ", "stream": "bars", "timeframe": "1h"},
            ]
        },
        "nodes": [
            {"type": "source.market_bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
            {"type": "source.market_bars", "config": {"symbol": "MNQ", "timeframe": "1h"}},
        ],
    }

    assert normalize_workflow_payload_timeframes(workflow) == "1h"
    assert workflow["executionProfile"]["timeframe"] == "1h"
    assert workflow["universeSpec"]["primaryTimeframe"] == "1h"
    assert [
        item["timeframe"] for item in workflow["dataSubscriptionSpec"]["subscriptions"]
    ] == ["5m", "1h"]


def test_missing_primary_uses_smallest_subscription_timeframe_without_market_nodes() -> None:
    workflow = {
        "executionProfile": {},
        "universeSpec": {},
        "dataSubscriptionSpec": {
            "subscriptions": [
                {"subscriptionId": "bars:SPY:1m", "symbol": "SPY", "stream": "bars", "timeframe": "1m"}
            ]
        },
        "nodes": [],
    }

    assert normalize_workflow_payload_timeframes(workflow) == "1m"
    assert workflow["dataSubscriptionSpec"]["subscriptions"][0]["timeframe"] == "1m"
