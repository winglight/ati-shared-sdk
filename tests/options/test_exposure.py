import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.exposure import AccountExposureClaim, ExposureCommit, ExposureReserve
from ati_shared_sdk.common.options.errors import OptionDomainError
from tests.options.test_orders_control import TARGET


def claim():
    return dict(execution_target=TARGET.model_dump(mode="json"), owner_domain="LEGACY", owner_id="intent", command_id="reserve-command",
        opening_or_reducing="OPENING", required_cash="1.000000000001", required_buying_power="1.000000000001", incremental_max_loss_cash="1",
        contract_deltas=[dict(instrument_id="stock-SPY", asset_class="US_EQUITY", signed_quantity="0.000000000001")],
        estimation_source="certified-stock-limit-v1", estimation_as_of="2026-10-05T14:00:00Z", broker_snapshot_id="broker-snapshot", expires_at="2026-10-05T14:00:05Z")


def test_generic_claim_retains_exact_amounts_and_does_not_require_option_spec():
    value = AccountExposureClaim.model_validate(claim())
    assert value.required_cash == "1.000000000001" and value.contract_deltas[0].signed_quantity == "0.000000000001"
    reserve = ExposureReserve(claim=value, account_checkpoint="a"*64, order_payload_hash="b"*64)
    assert reserve.model_dump(mode="json")["claim"] == value.model_dump(mode="json")


@pytest.mark.parametrize("case", ["float", "zero", "negative", "duplicate", "expired", "no_delta", "zero_delta", "missing_context", "fake_authority"])
def test_claim_cannot_replace_missing_cost_or_authority_with_defaults(case):
    value=claim()
    if case=="float": value["required_cash"]=1.0
    if case=="zero":
        for key in ("required_cash", "required_buying_power", "incremental_max_loss_cash"): value[key]="0"
    if case=="negative": value["required_buying_power"]="-1"
    if case=="duplicate": value["contract_deltas"]*=2
    if case=="expired": value["expires_at"]=value["estimation_as_of"]
    if case=="no_delta": value["contract_deltas"]=[]
    if case=="zero_delta": value["contract_deltas"][0]["signed_quantity"]="0"
    if case=="missing_context": value["execution_target"].pop("expected_generation")
    if case=="fake_authority": value["protection_ready"]=True
    with pytest.raises((ValidationError, OptionDomainError)):
        AccountExposureClaim.model_validate(value)


def test_commit_cannot_assert_its_own_protection_readiness():
    payload=dict(context=TARGET.model_dump(mode="json"),command_id="claim-command",order_id="order",order_payload_hash="a"*64,expected_version=1)
    ExposureCommit.model_validate(payload)
    with pytest.raises(ValidationError):
        ExposureCommit.model_validate({**payload,"protection_ready":True})
