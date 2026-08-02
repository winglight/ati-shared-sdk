from __future__ import annotations

from copy import deepcopy

from ati_shared_sdk.common.workflow_capabilities import (
    WorkflowCapabilityBindingV1,
    validate_workflow_capability_binding,
)
from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowNode,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


EQUITY_ID = "equity:SPY:NASDAQ"
PERPETUAL_ID = "crypto-perp:BTC-USDT:MOCK"


def _instrument(
    instrument_id: str,
    asset_class: str,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "schemaVersion": "instrument.v1",
        "instrumentId": instrument_id,
        "assetClass": asset_class,
        "displaySymbol": "SPY" if asset_class == "EQUITY" else "BTCUSDT-PERP",
        "venue": "NASDAQ" if asset_class == "EQUITY" else "MOCK",
        "quoteCurrency": "USD" if asset_class == "EQUITY" else "USDT",
        "settlementCurrency": "USD" if asset_class == "EQUITY" else "USDT",
        "contractMultiplier": "1",
        "tickSize": "0.01" if asset_class == "EQUITY" else "0.1",
        "quantityStep": "1" if asset_class == "EQUITY" else "0.001",
        "minimumQuantity": "1" if asset_class == "EQUITY" else "0.001",
        "tradingCalendarId": "US_EQUITY" if asset_class == "EQUITY" else "CRYPTO_24X7",
        "valuationPolicyId": "equity.usd.v1" if asset_class == "EQUITY" else "crypto.perpetual.mark.v1",
        "metadataVersion": 1,
    }
    if asset_class == "CRYPTO_PERPETUAL":
        payload.update(
            {
                "baseCurrency": "BTC",
                "perpetualContractKind": "LINEAR",
                "minimumNotional": "5",
            }
        )
    return payload


def _subscription(instrument_id: str, data_type: str) -> dict[str, object]:
    return {
        "schemaVersion": "market-data-subscription.v2",
        "subscriptionId": f"subscription:{instrument_id}:{data_type}",
        "instrumentId": instrument_id,
        "role": "primary" if instrument_id == EQUITY_ID else "context",
        "dataType": data_type,
        "objectSchemaVersion": f"market-data.{data_type}.v1",
        "requiredCapabilityId": f"market_data.{data_type}.v1",
        "priceField": data_type,
        "calendarId": "US_EQUITY" if instrument_id == EQUITY_ID else "CRYPTO_24X7",
        "realtimeRequired": True,
        "freshnessLimit": "PT5S",
        "alignmentPolicy": "event_time_backward",
    }


def _binding_payload() -> dict[str, object]:
    return {
        "schemaVersion": "workflow-capability-binding.v1",
        "instruments": [
            _instrument(EQUITY_ID, "EQUITY"),
            _instrument(PERPETUAL_ID, "CRYPTO_PERPETUAL"),
        ],
        "dataPlan": {
            "schemaVersion": "multi-asset-data-plan.v2",
            "executionMode": "single_asset",
            "universe": {
                "schemaVersion": "strategy-universe.v2",
                "observationUniverse": [EQUITY_ID, PERPETUAL_ID],
                "decisionUniverse": [EQUITY_ID],
                "executionUniverse": [EQUITY_ID],
            },
            "subscriptions": [
                _subscription(EQUITY_ID, "quote"),
                _subscription(PERPETUAL_ID, "mark"),
                _subscription(PERPETUAL_ID, "index"),
                _subscription(PERPETUAL_ID, "funding"),
            ],
        },
        "riskDomainByInstrument": {
            EQUITY_ID: "legacy_us_equity_future",
            PERPETUAL_ID: "crypto_perpetual_24x7",
        },
        "availableDecisionCapabilities": [],
        "availableExecutionCapabilities": [],
    }


def test_u5_binding_accepts_structural_perpetual_context_without_execution() -> None:
    binding = WorkflowCapabilityBindingV1.model_validate(_binding_payload())

    issues = validate_workflow_capability_binding(
        binding,
        node_requirements=[
            {
                "nodeId": "mark",
                "requiredAssetClasses": ["CRYPTO_PERPETUAL"],
                "requiredDataCapabilities": ["market_data.mark.v1"],
            }
        ],
    )

    assert issues == []


def test_u5_binding_blocks_crypto_execution_and_declared_execution_authority() -> None:
    payload = _binding_payload()
    data_plan = payload["dataPlan"]
    assert isinstance(data_plan, dict)
    universe = data_plan["universe"]
    assert isinstance(universe, dict)
    universe["decisionUniverse"] = [PERPETUAL_ID]
    universe["executionUniverse"] = [PERPETUAL_ID]
    subscriptions = data_plan["subscriptions"]
    assert isinstance(subscriptions, list)
    for subscription in subscriptions:
        subscription["role"] = (
            "primary"
            if subscription["instrumentId"] == PERPETUAL_ID
            and subscription["dataType"] == "mark"
            else "context"
        )
    payload["availableExecutionCapabilities"] = ["broker.crypto.order.v1"]

    issues = validate_workflow_capability_binding(
        WorkflowCapabilityBindingV1.model_validate(payload)
    )

    assert {item.code for item in issues} >= {
        "u5_asset_execution_capability_unavailable",
        "u5_real_execution_capability_forbidden",
    }


def test_u5_binding_blocks_missing_risk_and_node_data_capabilities() -> None:
    payload = deepcopy(_binding_payload())
    data_plan = payload["dataPlan"]
    assert isinstance(data_plan, dict)
    subscriptions = data_plan["subscriptions"]
    assert isinstance(subscriptions, list)
    data_plan["subscriptions"] = [
        item for item in subscriptions if item["dataType"] not in {"index", "funding"}
    ]

    issues = validate_workflow_capability_binding(
        WorkflowCapabilityBindingV1.model_validate(payload),
        node_requirements=[
            {
                "nodeId": "funding",
                "requiredAssetClasses": ["CRYPTO_PERPETUAL"],
                "requiredDataCapabilities": ["market_data.funding.v1"],
            }
        ],
    )

    assert {item.code for item in issues} >= {
        "u5_risk_domain_data_capability_missing",
        "u5_node_data_capability_missing",
    }


def test_u5_binding_blocks_unavailable_node_decision_and_execution_capabilities() -> None:
    binding = WorkflowCapabilityBindingV1.model_validate(_binding_payload())

    issues = validate_workflow_capability_binding(
        binding,
        node_requirements=[
            {
                "nodeId": "future-node",
                "decisionCapabilityId": "decision.crypto.v1",
                "executionCapabilityId": "execution.crypto.v1",
            }
        ],
    )

    assert {item.code for item in issues} == {
        "u5_node_decision_capability_unavailable",
        "u5_node_execution_capability_unavailable",
    }


def test_u5_node_capabilities_are_bound_to_its_explicit_instrument() -> None:
    binding = WorkflowCapabilityBindingV1.model_validate(_binding_payload())

    issues = validate_workflow_capability_binding(
        binding,
        node_requirements=[
            {
                "nodeId": "mark",
                "instrumentId": EQUITY_ID,
                "requiredAssetClasses": ["CRYPTO_PERPETUAL"],
                "requiredDataCapabilities": ["market_data.mark.v1"],
            }
        ],
    )

    assert {item.code for item in issues} == {
        "u5_node_asset_capability_missing",
        "u5_node_data_capability_missing",
    }


def test_shared_workflow_validator_blocks_u5_structural_node_execution() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-u5-shared-fail-closed",
        name="U5 Shared Fail Closed",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="mark",
                type="source.crypto_mark",
                title="Mark",
                config={"instrumentId": PERPETUAL_ID},
            )
        ],
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert "u5_structural_node_execution_unavailable" in {
        item.code for item in issues
    }
