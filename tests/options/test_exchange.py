"""Account transport uses plain JSON and closed definition DTOs."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.canonical import canonical_bytes, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exchange import (
    ExchangeAudience, SelectionDeliveryReader, SelectionDelivery,
)
from ati_shared_sdk.common.options.models import OptionSelection, SelectionBundlePayload
from ati_shared_sdk.common.options.selection_expiry import selection_expiry_at
from pydantic import ValidationError


def payload(now):
    selection = json.loads((Path(__file__).parent / "fixtures/golden-lifecycle.json").read_text())["selection"]
    selection.update(target_at=None, view=None)
    selection["content_hash"] = content_hash("OptionSelection", selection)
    selection = OptionSelection.model_validate(selection)
    wire = dict(schema="options.exchange/2.0", kind="SELECTION_BUNDLE", bundle_id="bundle", iss="fixture-studio",
        aud="fixture-local-paper", tenant_id="tenant", instance_id="instance", environment="PAPER", jti="delivery",
        iat=int(now.timestamp()), nbf=int(now.timestamp()), exp=int(now.timestamp()) + 60, payload_hash="0" * 64,
        selections=[selection.model_dump(mode="json", by_alias=True)])
    wire["payload_hash"] = content_hash("SelectionBundlePayload", wire)
    return SelectionBundlePayload.model_validate(wire)


def test_plain_json_delivery_checks_schema_scope_and_expiry_without_keys():
    now = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    audience = ExchangeAudience('tenant', 'instance', 'PAPER', 'fixture-local-paper')
    reader = SelectionDeliveryReader(audience, clock=lambda: now)
    bundle = payload(now)
    delivery = SelectionDelivery(payload=bundle, request_id='request')
    assert reader.read(delivery) == bundle
    wire = delivery.model_dump(mode='json', by_alias=True)
    assert wire['transport_version'] == '2.0' and wire['payload']['selections']
    assert not {'jws', 'signature', 'kid', 'rights'} & wire.keys()
    with pytest.raises(OptionDomainError, match='EXCHANGE_AUDIENCE_MISMATCH'):
        SelectionDeliveryReader(ExchangeAudience('tenant', 'other', 'PAPER', 'fixture-local-paper'), clock=lambda: now).read(delivery)
    with pytest.raises(OptionDomainError, match='BUNDLE_EXPIRED'):
        SelectionDeliveryReader(audience, clock=lambda: now + timedelta(seconds=61)).read(delivery)
    with pytest.raises(ValidationError):
        SelectionDelivery.model_validate(dict(transport_version='1.0', content_type=wire['content_type'], jws='obsolete', request_id='request'))


def test_saved_combination_delivery_remains_valid_until_option_expiry():
    now = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    wire = payload(now).model_dump(mode="json", by_alias=True)
    expiry = selection_expiry_at(wire["selections"][0])
    wire["exp"] = int(expiry.timestamp())
    wire["payload_hash"] = content_hash("SelectionBundlePayload", wire)
    assert SelectionBundlePayload.model_validate(wire).exp == int(expiry.timestamp())
    wire["exp"] += 1
    wire["payload_hash"] = content_hash("SelectionBundlePayload", wire)
    with pytest.raises(ValidationError, match="earliest option expiry"):
        SelectionBundlePayload.model_validate(wire)


@pytest.mark.parametrize('field', ['rights', 'license_reference', 'retain_until', 'raw_market_data', 'quotes'])
def test_definition_only_bundle_has_no_export_permission_or_market_data_fields(field):
    now = datetime(2026, 10, 5, 14, tzinfo=timezone.utc)
    wire = payload(now).model_dump(mode='json', by_alias=True)
    assert wire['schema'] == 'options.exchange/2.0'
    assert 'rights' not in wire
    wire[field] = {}
    with pytest.raises((ValidationError, OptionDomainError)):
        SelectionBundlePayload.model_validate(wire)
