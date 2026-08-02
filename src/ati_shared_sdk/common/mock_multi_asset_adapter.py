"""Deterministic U5 mock adapter; never connects to a broker or execution target."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .adapter_certification import AdapterCapabilityManifestV2
from .schemas.multi_asset_oms import BrokerReconciliationV1
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    canonical_runtime_payload,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
)

MockScenarioId = Literal[
    "partial_fill",
    "reject",
    "cancel_replace",
    "position_reconciliation",
    "balance_reconciliation",
]


class MockAdapterScenarioResultV1(UnifiedRuntimeModel):
    schema_version: Literal["mock-adapter-scenario-result.v1"] = Field(alias="schemaVersion")
    scenario_id: MockScenarioId = Field(alias="scenarioId")
    passed: Literal[True]
    payload: dict[str, Any]

    @model_validator(mode="after")
    def _validate_payload(self) -> "MockAdapterScenarioResultV1":
        canonical_runtime_payload(self.payload)
        return self


class MockAdapterFixtureV1(UnifiedRuntimeModel):
    schema_version: Literal["mock-adapter-fixture.v1"] = Field(alias="schemaVersion")
    adapter_id: str = Field(alias="adapterId")
    manifest_hash: str = Field(alias="manifestHash")
    scenario_results: list[MockAdapterScenarioResultV1] = Field(alias="scenarioResults")
    reconciliation: BrokerReconciliationV1
    fixture_hash: str | None = Field(default=None, alias="fixtureHash")

    @field_validator("adapter_id")
    @classmethod
    def _validate_adapter_id(cls, value: str) -> str:
        return _require_identifier(value, "adapterId")

    @model_validator(mode="after")
    def _validate_fixture(self) -> "MockAdapterFixtureV1":
        scenario_ids = [item.scenario_id for item in self.scenario_results]
        if len(set(scenario_ids)) != len(scenario_ids):
            raise UnifiedRuntimeContractError("mock fixture scenarioIds must be unique")
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"fixtureHash"},
        )
        if self.fixture_hash is not None and self.fixture_hash != expected_hash:
            raise UnifiedRuntimeContractError("fixtureHash does not match mock adapter fixture")
        return self

    @property
    def passed_scenarios(self) -> list[str]:
        return sorted(item.scenario_id for item in self.scenario_results if item.passed)


class DeterministicMultiAssetMockAdapter:
    """Produces certification evidence only; it has no submit-order API by design."""

    execution_target_id = "execution-target:mock-u5:001"
    account_id = "account:mock-u5:001"
    instrument_id = "crypto-perp:BTC-USDT:MOCK"

    def __init__(self, manifest: AdapterCapabilityManifestV2) -> None:
        if not manifest.mock_only or manifest.environment != "SIMULATED":
            raise UnifiedRuntimeContractError(
                "deterministic U5 mock adapter requires a mock-only SIMULATED manifest"
            )
        self.manifest = manifest.with_computed_hash()

    def build_fixture(self, *, event_time: Any) -> MockAdapterFixtureV1:
        timestamp = canonical_utc_timestamp(event_time)
        identity = {
            "schemaVersion": "broker-order-identity.v2",
            "executionTargetId": self.execution_target_id,
            "brokerOrderId": "broker-order:mock-u5:001",
        }
        reconciliation = BrokerReconciliationV1.model_validate(
            {
                "schemaVersion": "broker-reconciliation.v1",
                "executionTargetId": self.execution_target_id,
                "orderUpdates": [
                    {
                        "schemaVersion": "broker-order-update.v2",
                        "identity": identity,
                        "commandId": "command:mock-u5:001",
                        "clientOrderId": "client-order:mock-u5:001",
                        "instrumentId": self.instrument_id,
                        "status": "PARTIALLY_FILLED",
                        "cumulativeFilledDecimal": "0.5",
                        "remainingDecimal": "0.5",
                        "averageFillPriceDecimal": "65000",
                        "eventTime": timestamp,
                        "availableAt": timestamp,
                    }
                ],
                "fills": [
                    {
                        "schemaVersion": "broker-fill.v2",
                        "fillId": "fill:mock-u5:001",
                        "brokerExecutionId": "broker-execution:mock-u5:001",
                        "orderIdentity": identity,
                        "instrumentId": self.instrument_id,
                        "positionGroupId": "position-group:mock-u5:001",
                        "legId": "leg:btc",
                        "side": "BUY",
                        "quantityDecimal": "0.5",
                        "priceDecimal": "65000",
                        "feeDecimal": "1.25",
                        "feeCurrency": "USDT",
                        "liquidityRole": "TAKER",
                        "eventTime": timestamp,
                        "availableAt": timestamp,
                    }
                ],
                "positions": [
                    {
                        "schemaVersion": "broker-position.v2",
                        "accountId": self.account_id,
                        "executionTargetId": self.execution_target_id,
                        "instrumentId": self.instrument_id,
                        "positionGroupId": "position-group:mock-u5:001",
                        "legId": "leg:btc",
                        "quantityDecimal": "0.5",
                        "averagePriceDecimal": "65000",
                        "markPriceDecimal": "65010",
                        "settlementCurrency": "USDT",
                        "eventTime": timestamp,
                        "availableAt": timestamp,
                    }
                ],
                "balances": [
                    {
                        "schemaVersion": "broker-balance.v2",
                        "accountId": self.account_id,
                        "executionTargetId": self.execution_target_id,
                        "currency": "USDT",
                        "balanceType": "AVAILABLE",
                        "amountDecimal": "10000",
                        "eventTime": timestamp,
                        "availableAt": timestamp,
                    }
                ],
            }
        )
        results = [
            MockAdapterScenarioResultV1(
                schemaVersion="mock-adapter-scenario-result.v1",
                scenarioId="partial_fill",
                passed=True,
                payload={"filledQuantityDecimal": "0.5", "remainingQuantityDecimal": "0.5"},
            ),
            MockAdapterScenarioResultV1(
                schemaVersion="mock-adapter-scenario-result.v1",
                scenarioId="reject",
                passed=True,
                payload={"reasonCode": "MOCK_CAPABILITY_REJECT"},
            ),
            MockAdapterScenarioResultV1(
                schemaVersion="mock-adapter-scenario-result.v1",
                scenarioId="cancel_replace",
                passed=True,
                payload={"cancelledBrokerOrderId": "broker-order:mock-u5:000", "replacementBrokerOrderId": "broker-order:mock-u5:001"},
            ),
            MockAdapterScenarioResultV1(
                schemaVersion="mock-adapter-scenario-result.v1",
                scenarioId="position_reconciliation",
                passed=True,
                payload={"positionCount": 1},
            ),
            MockAdapterScenarioResultV1(
                schemaVersion="mock-adapter-scenario-result.v1",
                scenarioId="balance_reconciliation",
                passed=True,
                payload={"balanceCount": 1},
            ),
        ]
        fixture = MockAdapterFixtureV1(
            schemaVersion="mock-adapter-fixture.v1",
            adapterId=self.manifest.adapter_id,
            manifestHash=self.manifest.manifest_hash,
            scenarioResults=results,
            reconciliation=reconciliation,
        )
        return fixture.model_copy(
            update={
                "fixture_hash": compute_runtime_contract_hash(
                    fixture,
                    exclude_root_fields={"fixtureHash"},
                )
            }
        )
