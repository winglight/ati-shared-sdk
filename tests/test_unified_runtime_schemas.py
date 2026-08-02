from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.schemas import (
    DataSnapshotManifestV1,
    InstrumentBindingSnapshotV1,
    InstrumentRefV1,
    MultiAssetDataPlanV2,
    RunManifestV1,
    UnifiedRuntimeContractError,
    canonical_decimal_string,
    canonical_runtime_json,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)

HASH_A = "a" * 64
HASH_B = "b" * 64


def _future_payload() -> dict[str, object]:
    return {
        "schemaVersion": "instrument.v1",
        "instrumentId": "future:ES:202609:CME",
        "assetClass": "FUTURE",
        "displaySymbol": "ESU6",
        "rootSymbol": "ES",
        "venue": "CME",
        "quoteCurrency": "USD",
        "settlementCurrency": "USD",
        "expiry": "2026-09-18",
        "contractMultiplier": "50.000",
        "tickSize": "0.2500",
        "quantityStep": 1,
        "minimumQuantity": "1.0",
        "tradingCalendarId": "CME_EQUITY_INDEX",
        "valuationPolicyId": "future.usd.v1",
        "metadataVersion": 1,
    }


def _run_manifest_payload() -> dict[str, object]:
    return {
        "schemaVersion": "run-manifest.v1",
        "runId": "run:u1a:001",
        "environment": "backtest",
        "clockMode": "event_time",
        "randomSeed": 7,
        "workflowId": "wf:single-asset",
        "workflowVersion": 3,
        "strategySpecHash": HASH_A,
        "workflowEngineVersion": "workflow-engine.v2",
        "nodeRegistryVersion": "node-registry.v2",
        "datasetSnapshotIds": ["snapshot:mnq:5m:v1", "snapshot:mnq:1h:v1"],
        "effectiveRuntimePlanId": "runtime-plan:shadow:001",
        "effectiveRuntimePlanHash": HASH_B,
        "portfolioModelVersion": "portfolio.single-asset.v1",
        "riskModelVersion": "risk.legacy-shadow.v1",
        "feeProfileRef": "fee_profile.ibkr_default.v1",
        "costModelVersion": "cost.v1",
        "fillModelVersion": "next_bar_open.v1",
        "executionModelVersion": "legacy-shadow.v1",
        "instrumentMetadataVersions": {"future:MNQ:202609:CME": 4},
        "codeCommits": {"cloud": "1" * 40, "ati-shared-sdk": "2" * 40},
        "sharedSdkProtocolFingerprint": HASH_A,
        "createdAt": "2026-08-02T08:00:00+08:00",
    }


def test_decimal_and_timestamp_values_are_canonical_and_fail_closed() -> None:
    assert canonical_decimal_string("001.2500") == "1.25"
    assert canonical_decimal_string("-0.000") == "0"
    assert canonical_utc_timestamp("2026-08-02T08:00:00+08:00") == "2026-08-02T00:00:00Z"

    with pytest.raises(UnifiedRuntimeContractError, match="must not be bool or float"):
        canonical_decimal_string(0.1)
    with pytest.raises(UnifiedRuntimeContractError, match="UTC offset"):
        canonical_utc_timestamp("2026-08-02T00:00:00")


def test_instrument_ref_round_trips_canonical_decimal_strings() -> None:
    instrument = InstrumentRefV1.model_validate(_future_payload())

    assert instrument.model_dump(by_alias=True, exclude_none=True) == {
        "schemaVersion": "instrument.v1",
        "instrumentId": "future:ES:202609:CME",
        "assetClass": "FUTURE",
        "displaySymbol": "ESU6",
        "rootSymbol": "ES",
        "venue": "CME",
        "quoteCurrency": "USD",
        "settlementCurrency": "USD",
        "expiry": "2026-09-18",
        "contractMultiplier": "50",
        "tickSize": "0.25",
        "quantityStep": "1",
        "minimumQuantity": "1",
        "tradingCalendarId": "CME_EQUITY_INDEX",
        "valuationPolicyId": "future.usd.v1",
        "metadataVersion": 1,
    }

    invalid = _future_payload()
    invalid["unknownDefault"] = "STK"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        InstrumentRefV1.model_validate(invalid)

    missing_version = _future_payload()
    missing_version.pop("schemaVersion")
    with pytest.raises(ValidationError, match="Field required"):
        InstrumentRefV1.model_validate(missing_version)


def test_asset_specific_identity_is_fail_closed() -> None:
    future = _future_payload()
    future.pop("expiry")
    with pytest.raises(ValidationError, match="rootSymbol and expiry"):
        InstrumentRefV1.model_validate(future)

    option = {**_future_payload(), "assetClass": "OPTION"}
    with pytest.raises(ValidationError, match="OPTION instruments require"):
        InstrumentRefV1.model_validate(option)


def test_binding_snapshot_requires_public_target_and_valid_expiry() -> None:
    payload = {
        "schemaVersion": "instrument-binding-snapshot.v1",
        "bindingId": "binding:mnq:paper:v1",
        "instrumentId": "future:MNQ:202609:CME",
        "marketDataTargetId": "market-data:cloud:paper",
        "adapterId": "adapter:cloud-market-data:v1",
        "brokerSymbol": "MNQU6",
        "metadataVersion": 4,
        "capabilityHash": HASH_A,
        "resolvedAt": "2026-08-02T00:00:00Z",
        "expiresAt": "2026-08-03T00:00:00Z",
    }
    binding = InstrumentBindingSnapshotV1.model_validate(payload)
    assert binding.execution_target_id is None

    payload.pop("marketDataTargetId")
    with pytest.raises(ValidationError, match="requires executionTargetId or marketDataTargetId"):
        InstrumentBindingSnapshotV1.model_validate(payload)


def test_data_snapshot_manifest_freezes_boundary_and_available_time() -> None:
    manifest = DataSnapshotManifestV1.model_validate(
        {
            "schemaVersion": "data-snapshot-manifest.v1",
            "snapshotId": "snapshot:mnq:5m:v1",
            "datasetId": "bars:future:MNQ:5m",
            "datasetVersion": "2026-08-01",
            "instrumentId": "future:MNQ:202609:CME",
            "role": "primary",
            "dataType": "bars",
            "timeframe": "5m",
            "priceField": "trade",
            "calendarId": "CME_EQUITY_INDEX",
            "boundarySemantics": "left_closed_right_open",
            "eventTimeStart": "2026-07-01T00:00:00Z",
            "eventTimeEndExclusive": "2026-07-02T00:00:00Z",
            "availableAtStart": "2026-07-01T00:05:00Z",
            "availableAtEnd": "2026-07-02T00:05:00Z",
            "rowCount": 276,
            "contentHash": HASH_A,
            "adjustmentPolicy": "raw_contract",
            "metadataVersion": 4,
        }
    )

    assert manifest.timeframe == "5m"
    assert manifest.boundary_semantics == "left_closed_right_open"


def _u2a_data_plan_payload() -> dict[str, object]:
    return {
        "schemaVersion": "multi-asset-data-plan.v2",
        "universe": {
            "schemaVersion": "strategy-universe.v2",
            "observationUniverse": [
                "future:MNQ:202609:CME",
                "future:MES:202609:CME",
            ],
            "decisionUniverse": ["future:MNQ:202609:CME"],
            "executionUniverse": ["future:MNQ:202609:CME"],
        },
        "subscriptions": [
            {
                "schemaVersion": "market-data-subscription.v2",
                "subscriptionId": "bars:mnq:5m",
                "instrumentId": "future:MNQ:202609:CME",
                "role": "primary",
                "dataType": "bars",
                "timeframe": "5m",
                "priceField": "trade",
                "calendarId": "CME_EQUITY_INDEX",
                "historyLookback": "500 bars",
                "realtimeRequired": True,
                "freshnessLimit": "10m",
                "alignmentPolicy": "primary_clock",
            },
            {
                "schemaVersion": "market-data-subscription.v2",
                "subscriptionId": "bars:mnq:1h",
                "instrumentId": "future:MNQ:202609:CME",
                "role": "context",
                "dataType": "bars",
                "timeframe": "1h",
                "priceField": "trade",
                "calendarId": "CME_EQUITY_INDEX",
                "historyLookback": "120 bars",
                "realtimeRequired": True,
                "freshnessLimit": "2h",
                "alignmentPolicy": "last_closed_bar",
            },
            {
                "schemaVersion": "market-data-subscription.v2",
                "subscriptionId": "bars:mes:1d",
                "instrumentId": "future:MES:202609:CME",
                "role": "reference",
                "dataType": "bars",
                "timeframe": "1d",
                "priceField": "trade",
                "calendarId": "CME_EQUITY_INDEX",
                "historyLookback": "90 bars",
                "realtimeRequired": False,
                "freshnessLimit": "2d",
                "alignmentPolicy": "last_closed_bar",
            },
        ],
    }


def test_u2a_data_plan_preserves_multi_asset_and_multi_timeframe_observations() -> None:
    plan = MultiAssetDataPlanV2.model_validate(_u2a_data_plan_payload())

    assert plan.universe.execution_universe == ["future:MNQ:202609:CME"]
    assert {(item.instrument_id, item.timeframe) for item in plan.subscriptions} == {
        ("future:MNQ:202609:CME", "5m"),
        ("future:MNQ:202609:CME", "1h"),
        ("future:MES:202609:CME", "1d"),
    }


def test_u2a_data_plan_does_not_treat_a_subscription_as_execution_authority() -> None:
    payload = _u2a_data_plan_payload()
    payload["universe"]["decisionUniverse"] = [
        "future:MNQ:202609:CME",
        "future:MES:202609:CME",
    ]
    payload["universe"]["executionUniverse"] = [
        "future:MNQ:202609:CME",
        "future:MES:202609:CME",
    ]

    with pytest.raises(ValidationError, match="exactly one executionUniverse"):
        MultiAssetDataPlanV2.model_validate(payload)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda payload: payload["subscriptions"][0].pop("timeframe"), "bars subscriptions require timeframe"),
        (
            lambda payload: payload["universe"].update(
                {"decisionUniverse": ["future:MES:202609:CME"]}
            ),
            "executionUniverse must be a subset",
        ),
        (
            lambda payload: payload["subscriptions"].pop(),
            "exactly match observationUniverse",
        ),
    ],
)
def test_u2a_data_plan_fails_closed_on_incomplete_boundaries(mutate: object, message: str) -> None:
    payload = _u2a_data_plan_payload()
    mutate(payload)

    with pytest.raises(ValidationError, match=message):
        MultiAssetDataPlanV2.model_validate(payload)


def test_data_snapshot_manifest_compares_fractional_window_times_chronologically() -> None:
    payload = {
        "schemaVersion": "data-snapshot-manifest.v1",
        "snapshotId": "snapshot:mnq:fractional:v1",
        "datasetId": "bars:future:MNQ:tick",
        "datasetVersion": "2026-08-02",
        "instrumentId": "future:MNQ:202609:CME",
        "role": "primary",
        "dataType": "trade",
        "priceField": "trade",
        "calendarId": "CME_EQUITY_INDEX",
        "boundarySemantics": "left_closed_right_open",
        "eventTimeStart": "2026-08-02T00:00:01Z",
        "eventTimeEndExclusive": "2026-08-02T00:00:01.500000Z",
        "availableAtStart": "2026-08-02T00:00:01.250000Z",
        "availableAtEnd": "2026-08-02T00:00:01.750000Z",
        "rowCount": 2,
        "contentHash": HASH_A,
        "adjustmentPolicy": "raw_contract",
        "metadataVersion": 1,
    }

    manifest = DataSnapshotManifestV1.model_validate(payload)
    assert manifest.event_time_end_exclusive.endswith(".500000Z")


def test_run_manifest_hash_is_deterministic_and_excludes_creation_time() -> None:
    first = RunManifestV1.model_validate(_run_manifest_payload())
    second_payload = deepcopy(_run_manifest_payload())
    second_payload["createdAt"] = "2026-08-02T00:01:00Z"
    second = RunManifestV1.model_validate(second_payload)

    assert first.compute_manifest_hash() == second.compute_manifest_hash()
    assert first.with_computed_hash().verify_manifest_hash() is True
    assert canonical_runtime_json(first).startswith('{"clockMode":"event_time"')
    assert compute_runtime_contract_hash({"b": 2, "a": 1}) == compute_runtime_contract_hash(
        {"a": 1, "b": 2}
    )

    invalid_hash = _run_manifest_payload()
    invalid_hash["manifestHash"] = HASH_A
    with pytest.raises(ValidationError, match="manifestHash does not match"):
        RunManifestV1.model_validate(invalid_hash)


def test_run_manifest_preserves_multiple_timeframe_snapshot_identities() -> None:
    manifest = RunManifestV1.model_validate(_run_manifest_payload())

    assert manifest.dataset_snapshot_ids == ["snapshot:mnq:5m:v1", "snapshot:mnq:1h:v1"]

    duplicate = _run_manifest_payload()
    duplicate["datasetSnapshotIds"] = ["snapshot:mnq:5m:v1", "snapshot:mnq:5m:v1"]
    with pytest.raises(ValidationError, match="must be unique"):
        RunManifestV1.model_validate(duplicate)
