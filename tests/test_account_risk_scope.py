import hashlib
import json
import pytest
from datetime import datetime, timezone
from ati_shared_sdk.common.account_risk_scope import (
    build_account_risk_scope,
    parse_account_risk_scope,
    account_risk_admission_ready,
    parse_account_risk_halt,
)


def built():
    return build_account_risk_scope(
        adapter_id=" TEST_PROFILE ",
        account=" SYNTHETIC_A ",
        broker_account_id=" logical-a ",
        source_binding_verified=True,
    )


def test_canonical_scope_exactly_preserves_existing_v2_algorithm():
    scope, metadata = built()
    canonical = {
        "schemaVersion": "account-risk-identity.v2",
        "adapter_id": "test_profile",
        "broker_account_id": "logical-a",
        "account_fingerprint": hashlib.sha256(b"SYNTHETIC_A").hexdigest(),
    }
    expected = (
        "v2:"
        + hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    assert scope == expected
    assert metadata == {
        **canonical,
        "legacy_scope": "account:logical-a",
        "sourceBindingVerified": True,
    }
    assert "SYNTHETIC_A" not in json.dumps(metadata)


@pytest.mark.parametrize("encoding", ["mapping", "json", "bytes"])
def test_parse_verifies_key_and_derives_legacy_scope(encoding):
    scope, metadata = built()
    metadata["legacy_scope"] = "arbitrary-unsafe-key"
    value = metadata if encoding == "mapping" else json.dumps(metadata)
    if encoding == "bytes":
        value = value.encode()
    identity = parse_account_risk_scope(scope, value)
    assert identity["legacy_scope"] == "account:logical-a"
    assert "sourceBindingVerified" not in identity
    assert account_risk_admission_ready(identity, b"100", b"VERIFIED")


@pytest.mark.parametrize("value", [False, "true", 1, None])
def test_source_binding_marker_must_be_strict_true(value):
    scope, metadata = built()
    metadata["sourceBindingVerified"] = value
    assert parse_account_risk_scope(scope, metadata) is None
    with pytest.raises(ValueError, match="not verified"):
        build_account_risk_scope(
            adapter_id="test_profile",
            account="SYNTHETIC_A",
            broker_account_id="logical-a",
            source_binding_verified=value,
        )


@pytest.mark.parametrize("value", [None, "not json", b"\xff", [], {"schemaVersion": "other"}])
def test_malformed_metadata_is_unverified(value):
    assert parse_account_risk_scope("v2:unknown", value) is None


def test_changed_actual_account_or_adapter_cannot_reuse_scope():
    scope, metadata = built()
    changed, _ = build_account_risk_scope(
        adapter_id="test_profile",
        account="SYNTHETIC_B",
        broker_account_id="logical-a",
        source_binding_verified=True,
    )
    assert scope != changed and parse_account_risk_scope(changed, metadata) is None
    metadata["adapter_id"] = "other_profile"
    assert parse_account_risk_scope(scope, metadata) is None


def test_unbound_identity_has_incomplete_diagnostic_evidence():
    scope, metadata = build_account_risk_scope(adapter_id="test_profile", account="SYNTHETIC_A")
    identity = parse_account_risk_scope(scope, metadata)
    assert identity is not None and identity["broker_account_id"] is None
    assert not account_risk_admission_ready(identity, 100, "VERIFIED")


@pytest.mark.parametrize("initial", [None, "", "invalid", 0, -1, "nan", "inf", "-inf", True, {}])
def test_diagnostic_reports_missing_invalid_or_nonpositive_baseline(initial):
    scope, metadata = built()
    assert not account_risk_admission_ready(
        parse_account_risk_scope(scope, metadata), initial, "VERIFIED"
    )


@pytest.mark.parametrize("evidence", [None, "", "UNVERIFIED", " VERIFIED ", b"\xff", True])
def test_diagnostic_reports_unproven_trade_history(evidence):
    scope, metadata = built()
    assert not account_risk_admission_ready(
        parse_account_risk_scope(scope, metadata), 100, evidence
    )


@pytest.mark.parametrize("daily, until, blocked, unknown", [
    (None, None, False, False), ("0", "", False, False),
    (b"1", None, True, False), ("broken", None, False, True),
    (b"\xff", None, False, True), (None, b"\xff", False, True),
    (None, "broken", False, True),
    ("1", "broken", True, True),
    (b"1", b"\xff", True, True),
    ("broken", "2026-10-20T00:00:00+00:00", True, True),
    (b"\xff", "2026-10-20T00:00:00+00:00", True, True),
    (None, "2026-10-20T00:00:00+00:00", True, False),
    (None, "2026-10-18T00:00:00+00:00", False, False),
    (None, "2026-10-20T00:00:00", True, False),
])
def test_risk_and_orders_share_exact_halt_interpretation(daily, until, blocked, unknown):
    state = parse_account_risk_halt(daily, until)
    assert state.unknown is unknown
    assert state.blocked(datetime(2026, 10, 19, tzinfo=timezone.utc)) is blocked
