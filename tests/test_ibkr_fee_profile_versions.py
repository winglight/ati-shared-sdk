"""Current IB fees and immutable historical replay contracts (BUG377)."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.execution_templates import (
    FEE_PROFILE_IBKR_DEFAULT, FeeFill, calculate_fill_fees, get_fee_profiles,
    materialize_task_template, resolve_fee_profile, resolve_task_template,
)
from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin


def fill_total(profile, symbol, quantity=1, side="buy", asset="FUT", price=100):
    return calculate_fill_fees(profile, FeeFill(
        product=symbol, assetClass=asset, side=side, quantity=quantity, price=price,
    )).total


@pytest.mark.parametrize("symbol", ["MNQ", "MES", "MNQZ6", "MESZ2026", "FUT:MNQ", "FUT:MESZ6"])
@pytest.mark.parametrize("quantity", [1, 3])
def test_current_micro_fee_is_122_round_trip(symbol, quantity):
    profile = FEE_PROFILE_IBKR_DEFAULT
    assert profile.fee_profile_id == "fee_profile.ibkr_default.v2"
    assert fill_total(profile, symbol, quantity) == Decimal("0.61") * quantity
    assert sum(fill_total(profile, symbol, quantity, side) for side in ("buy", "sell")) == Decimal("1.22") * quantity


def test_historical_profile_and_template_hashes_are_unchanged():
    old = resolve_fee_profile("fee_profile.ibkr_default.v1")
    assert old.profile_hash == "sha256:6f589f7bb901b12aeff87ed29716f317ef70d70dd16ccbe9236f8135e686541c"
    template = resolve_task_template("run_template.default", version="1")
    assert template.template_hash == "sha256:71157edbdfe17dcc0f5659e3ede6ef5d6f2104909c238497a7c957edc92cc86e"
    for symbol in ("MNQ", "MES"):
        assert fill_total(old, symbol) == Decimal("0.62")
    assert FEE_PROFILE_IBKR_DEFAULT.profile_hash != old.profile_hash


@pytest.mark.parametrize("run_type", ["backtest", "simulation"])
def test_new_default_template_uses_current_profile_and_old_template_replays(run_type):
    current = materialize_task_template("run_template.default", run_type)
    historical = materialize_task_template("run_template.default", run_type, version="1")
    assert current["templateVersion"] == "2"
    assert current["defaults"]["execution"]["feeProfileId"] == "fee_profile.ibkr_default.v2"
    assert current["feeProfile"]["feeProfileId"] == "fee_profile.ibkr_default.v2"
    assert historical["feeProfile"]["feeProfileId"] == "fee_profile.ibkr_default.v1"
    assert historical["defaults"]["execution"]["feeProfileId"] == "fee_profile.ibkr_default.v1"


def test_only_current_profile_is_selectable_and_returned_copies_are_isolated():
    ids = {p.fee_profile_id for p in get_fee_profiles()}
    assert "fee_profile.ibkr_default.v2" in ids
    assert "fee_profile.ibkr_default.v1" not in ids
    old = resolve_fee_profile("fee_profile.ibkr_default.v1")
    old.components[0].product_rates["MNQ"] = Decimal("999")
    assert fill_total(resolve_fee_profile(old.fee_profile_id), "MNQ") == Decimal("0.62")


@pytest.mark.parametrize("symbol,asset", [(s,"FUT") for s in ("MYM","M2K","NQ","ES","YM","RTY")] + [("AAPL","STK")])
def test_other_product_fees_are_unchanged(symbol, asset):
    old = resolve_fee_profile("fee_profile.ibkr_default.v1")
    for quantity in (1, 30, 1000):
        assert fill_total(old, symbol, quantity, asset=asset) == fill_total(FEE_PROFILE_IBKR_DEFAULT, symbol, quantity, asset=asset)


def execution(profile=None, override=None, model="IBKR_DEFAULT"):
    return SimpleNamespace(commission_per_contract=override, fee_profile_id=profile, commission_model=model)


@pytest.mark.parametrize("symbol", ["MNQ", "MES", "MNQZ6", "FUT:MESZ6"])
@pytest.mark.parametrize("model", ["IBKR_DEFAULT", "ibkr", "interactive_brokers"])
def test_legacy_model_fallback_stays_frozen_while_explicit_current_uses_v2(symbol, model):
    runtime = HistoricalEconomicsMixin()
    kwargs = dict(symbol=symbol, quantity=3, entry_price=100, exit_price=101)
    fallback = runtime._backtest_fill_commissions(execution(model=model), **kwargs)
    explicit = runtime._backtest_fill_commissions(execution(FEE_PROFILE_IBKR_DEFAULT.fee_profile_id), **kwargs)
    assert fallback == pytest.approx((1.86, 1.86))
    assert explicit == pytest.approx((1.83, 1.83))
    assert runtime._backtest_fill_commissions(execution("fee_profile.ibkr_default.v1"), **kwargs) == pytest.approx((1.86, 1.86))
    assert runtime._backtest_fill_commissions(execution(FEE_PROFILE_IBKR_DEFAULT.fee_profile_id, 2), **kwargs) == (6, 6)


@pytest.mark.parametrize("symbol,side_fee", [("MYM",.62),("M2K",.62),("ES",.85),("DAX",.85)])
def test_other_model_only_future_rates_are_preserved(symbol, side_fee):
    assert HistoricalEconomicsMixin._commission_rate(execution(),symbol) == ("per_contract",side_fee)
