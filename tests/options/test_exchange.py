"""Production transport uses real ephemeral Ed25519 keys and frozen DTOs."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ati_shared_sdk.common.options.canonical import canonical_bytes, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exchange import (
    ExchangeAudience, SelectionExchangeVerifier, TrustedExchangeKey, decode, encode, sign_selection_bundle,
)
from ati_shared_sdk.common.options.models import OptionSelection, SelectionBundlePayload
from ati_shared_sdk.common.options.selection_expiry import selection_expiry_at
from pydantic import ValidationError


def payload(now):
    selection = json.loads((Path(__file__).parent / "fixtures/golden-lifecycle.json").read_text())["selection"]
    selection.update(target_at=None, view=None)
    selection["content_hash"] = content_hash("OptionSelection", selection)
    selection = OptionSelection.model_validate(selection)
    wire = dict(schema="options.exchange/1.0", kind="SELECTION_BUNDLE", bundle_id="bundle", iss="fixture-studio",
        aud="fixture-local-paper", tenant_id="tenant", instance_id="instance", environment="PAPER", jti="delivery",
        iat=int(now.timestamp()), nbf=int(now.timestamp()), exp=int(now.timestamp()) + 60, payload_hash="0" * 64,
        selections=[selection.model_dump(mode="json", by_alias=True)], rights=dict(license_reference="fixture-license",
            purpose="LOCAL_REVIEW", exported_fields=["selections"], retain_until=utc_string(now + timedelta(minutes=5)),
            raw_market_data_included=False))
    wire["payload_hash"] = content_hash("SelectionBundlePayload", wire)
    return SelectionBundlePayload.model_validate(wire)


def test_signed_selection_exchange_checks_signature_scope_time_and_revocation():
    now = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    key = Ed25519PrivateKey.generate()
    trust = {"fixture-key": TrustedExchangeKey("fixture-studio", key.public_key())}
    audience = ExchangeAudience("tenant", "instance", "PAPER", "fixture-local-paper")
    verifier = SelectionExchangeVerifier(audience, trust, clock=lambda: now)
    bundle = payload(now)
    signed = sign_selection_bundle(bundle, private_key=key, kid="fixture-key", request_id="request")
    assert verifier.verify(signed) == bundle
    header, encoded, signature = signed.jws.split(".")
    changed = json.loads(decode(encoded)); changed["instance_id"] = "elsewhere"
    altered = signed.model_copy(update={"jws": header + "." + encode(canonical_bytes(changed)) + "." + signature})
    with pytest.raises(OptionDomainError, match="EXCHANGE_SIGNATURE_INVALID"):
        verifier.verify(altered)
    with pytest.raises(OptionDomainError, match="EXCHANGE_AUDIENCE_MISMATCH"):
        SelectionExchangeVerifier(ExchangeAudience("tenant", "other", "PAPER", "fixture-local-paper"), trust, clock=lambda: now).verify(signed)
    with pytest.raises(OptionDomainError, match="BUNDLE_EXPIRED"):
        SelectionExchangeVerifier(audience, trust, clock=lambda: now + timedelta(seconds=91)).verify(signed)
    with pytest.raises(OptionDomainError, match="EXCHANGE_KEY_UNTRUSTED"):
        SelectionExchangeVerifier(audience, {"fixture-key": TrustedExchangeKey("fixture-studio", key.public_key(), revoked=True)}).verify(signed)


def test_saved_combination_delivery_remains_valid_until_option_expiry():
    now = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    wire = payload(now).model_dump(mode="json", by_alias=True)
    expiry = selection_expiry_at(wire["selections"][0])
    wire["exp"] = int(expiry.timestamp())
    wire["rights"]["retain_until"] = utc_string(expiry + timedelta(days=1))
    wire["payload_hash"] = content_hash("SelectionBundlePayload", wire)
    assert SelectionBundlePayload.model_validate(wire).exp == int(expiry.timestamp())
    wire["exp"] += 1
    wire["payload_hash"] = content_hash("SelectionBundlePayload", wire)
    with pytest.raises(ValidationError, match="earliest option expiry"):
        SelectionBundlePayload.model_validate(wire)
