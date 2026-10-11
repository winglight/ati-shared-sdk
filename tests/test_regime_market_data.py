from copy import deepcopy

import pytest

from ati_shared_sdk.common.strategy_semantics.regime_market_data import (
    REGIME_SOURCE_SCHEMA_VERSION, RETROSPECTIVE_AVAILABILITY_BASIS, adapt_regime_market_rows,
)
from ati_shared_sdk.common.strategy_semantics.regime_runtime import EXAMPLE_DATA_CONFIG, RegimeRuntime


def frame():
    config = {**EXAMPLE_DATA_CONFIG, "timestampLabel": "start", "snapshotMode": "retrospective"}
    row = {"timestamp": "2026-01-02T14:30:00Z", "close": 100, "regimeSource": {
        "schemaVersion": REGIME_SOURCE_SCHEMA_VERSION, "dataConfig": config,
        "referenceSelectionStartedAt": "2026-01-02T14:32:00Z",
        "referencePreparedAt": "2026-01-02T14:33:00Z", "snapshotObservedAt": "2026-01-02T14:33:00Z",
        "sourceDatasetVersion": "source-v1", "sourceManifestHash": "a" * 64,
        "contract": "FIXTURE", "actualPIT": False,
        "calendar": {"barEnd": "2026-01-02T14:31:00Z", "sessionId": "exchange-session",
                     "expectedPreviousEnd": "2026-01-02T14:30:00Z", "sessionExpectedBarCount": 390},
    }}
    return config, row


def test_retrospective_bridge_preserves_source_and_separates_logical_clock():
    config, row = frame()
    row.update(available_at="2026-02-01T00:00:00Z", revisionAvailableAt="2026-02-02T00:00:00Z")
    saved = deepcopy(row)
    resolved = adapt_regime_market_rows([row], config)[0]
    assert row == saved
    assert resolved["availableAt"] == resolved["barEnd"] == "2026-01-02T14:31:00Z"
    assert resolved["sourceAvailableAt"] == row["available_at"]
    assert resolved["sourceRevisionAvailableAt"] == row["revisionAvailableAt"]
    assert resolved["actualPIT"] is False
    assert resolved["availabilityBasis"] == RETROSPECTIVE_AVAILABILITY_BASIS
    assert resolved["sessionExpectedBarCount"] == 390


@pytest.mark.parametrize("change", [
    {"symbol": "OTHER"}, {"timeframe": "1d"}, {"session": "RTH"},
    {"calendarVersion": "different"}, {"dataVersion": "other"},
    {"sessionId": "wrong"}, {"expectedPreviousEnd": None},
    {"expectedPreviousEnd": "2026-01-02T14:29:00Z"},
    {"barEnd": "2026-01-02T14:30:00Z"}, {"contract": "OTHER"},
])
def test_source_sidecar_never_overwrites_conflicting_row_identity(change):
    config, row = frame()
    row.update(change)
    resolved = adapt_regime_market_rows([row], config)[0]
    assert resolved["is_closed"] is False
    assert resolved["regimeBridgeError"]


def test_wrong_source_version_cannot_rebind_configuration():
    config, row = frame()
    config = {**config, "dataVersion": "different"}
    assert adapt_regime_market_rows([row], config)[0]["regimeBridgeError"] == "source_data_identity_mismatch"


def test_preparation_completion_does_not_close_bar_captured_while_open():
    config, row = frame()
    row["regimeSource"]["referenceSelectionStartedAt"] = "2026-01-02T14:30:30Z"
    resolved = adapt_regime_market_rows([row], config)[0]
    assert resolved["is_closed"] is False
    assert resolved["regimeBridgeError"] == "snapshot_bar_not_closed"


def test_explicit_provisional_alias_is_never_overridden():
    config, row = frame()
    row["isClosed"] = False
    resolved = adapt_regime_market_rows([row], config)[0]
    assert resolved["isClosed"] is False


def test_frozen_provider_snapshot_is_not_actual_point_in_time():
    config, row = frame()
    config = {**config, "snapshotMode": "point_in_time"}
    row.update(availableAt="2026-01-02T14:31:00Z", is_closed=True)
    resolved = adapt_regime_market_rows([row], config)[0]
    assert resolved["is_closed"] is False
    assert resolved["regimeBridgeError"] == "point_in_time_provenance_unavailable"


def test_actual_source_clocks_survive_when_explicitly_attested():
    config, row = frame()
    config = {**config, "snapshotMode": "point_in_time"}
    row["regimeSource"]["actualPIT"] = True
    row.update(available_at="2026-01-02T14:31:02Z", revisionAvailableAt="2026-01-03T00:00:00Z", is_closed=True)
    resolved = adapt_regime_market_rows([row], config)[0]
    assert resolved["availableAt"] == row["available_at"]
    assert resolved["revisionAvailableAt"] == row["revisionAvailableAt"]


def test_plain_frame_keeps_missing_metadata_and_event_order():
    plain = [{"timestamp": "later", "close": 1}, {"timestamp": "earlier", "close": 2}]
    assert adapt_regime_market_rows(plain, EXAMPLE_DATA_CONFIG) == plain


def test_raw_equity_carry_needs_real_corporate_action_evidence():
    config, row = frame()
    row["regimeSource"]["rawEquityCorporateActionsUnverified"] = True
    assert "regimeBridgeError" not in adapt_regime_market_rows([row], config)[0]
    assert adapt_regime_market_rows([row], config, session_boundary="carry")[0]["regimeBridgeError"] == "raw_equity_carry_corporate_actions_unproven"


def test_rejected_pit_source_never_claims_actual_pit_in_runtime_evidence():
    config, row = frame()
    config = {**config, "snapshotMode": "point_in_time"}
    resolved = adapt_regime_market_rows([row], config)[0]
    evidence = next(iter(RegimeRuntime([{ "name": "variance_ratio_population_v1", "parameters": {"n": 4, "q": 2}}], data_config=config).push(resolved).values()))
    assert evidence["status"] == "invalid"
    assert evidence["actualPIT"] is False
    assert evidence["snapshotMode"] == "point_in_time"
    assert "point_in_time_provenance_unavailable" in evidence["reasons"]


def test_retrospective_evidence_cannot_be_promoted_by_input_claim():
    config, row = frame()
    row = adapt_regime_market_rows([row], config)[0]
    row["actualPIT"] = True
    evidence = next(iter(RegimeRuntime([{ "name": "variance_ratio_population_v1", "parameters": {"n": 4, "q": 2}}], data_config=config).push(row).values()))
    assert evidence["actualPIT"] is False
