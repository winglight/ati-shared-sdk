from __future__ import annotations

HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
HASH_D = "d" * 64


def effective_plan_request_payload() -> dict[str, object]:
    return {
        "schemaVersion": "effective-runtime-plan-compile-request.v1",
        "planId": "runtime-plan:shadow:001",
        "environment": "simulation",
        "workflowId": "workflow:single-asset",
        "workflowVersion": 3,
        "strategySpecHash": HASH_A,
        "deploymentId": "deployment:simulation:001",
        "accountId": "account:simulation:001",
        "deploymentBindingHash": HASH_B,
        "instruments": [
            {
                "schemaVersion": "instrument.v1",
                "instrumentId": "future:MNQ:202609:CME",
                "assetClass": "FUTURE",
                "displaySymbol": "MNQU6",
                "rootSymbol": "MNQ",
                "venue": "CME",
                "quoteCurrency": "USD",
                "settlementCurrency": "USD",
                "expiry": "2026-09-18",
                "contractMultiplier": "2",
                "tickSize": "0.25",
                "quantityStep": "1",
                "minimumQuantity": "1",
                "tradingCalendarId": "CME_EQUITY_INDEX",
                "valuationPolicyId": "future.usd.v1",
                "metadataVersion": 4,
            }
        ],
        "bindingSnapshots": [
            {
                "schemaVersion": "instrument-binding-snapshot.v1",
                "bindingId": "binding:mnq:simulation:v1",
                "instrumentId": "future:MNQ:202609:CME",
                "executionTargetId": "execution-target:simulation:001",
                "marketDataTargetId": "market-data-target:cloud:001",
                "adapterId": "adapter:simulation:v1",
                "brokerSymbol": "MNQU6",
                "metadataVersion": 4,
                "capabilityHash": HASH_C,
                "resolvedAt": "2026-08-02T00:00:00Z",
            }
        ],
        "policyRefs": [
            {
                "policyType": policy_type,
                "policyId": f"policy:{policy_type}:001",
                "version": "1",
                "contentHash": HASH_A,
            }
            for policy_type in (
                "strategy_risk",
                "account_risk",
                "asset_risk",
                "strategy_exit",
                "asset_exit",
                "account_execution",
                "execution_quality",
                "simulation_environment",
            )
        ],
        "profileRefs": [
            {"kind": "fee", "profileId": "fee:ibkr:v1", "version": "1", "contentHash": HASH_A},
            {"kind": "cost", "profileId": "cost:default:v1", "version": "1", "contentHash": HASH_B},
            {"kind": "fill", "profileId": "fill:next-bar:v1", "version": "1", "contentHash": HASH_C},
            {"kind": "execution", "profileId": "execution:sim:v1", "version": "1", "contentHash": HASH_D},
        ],
        "compiledAt": "2026-08-02T08:00:00+08:00",
    }

