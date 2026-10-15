"""Original SPY two-leg pricing formulas and the retained model input contract."""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.model_pricing import (
    ModelResearchInputs, TargetProfitCap, calculate_research_proposals, profit_cap_limit, threshold_limit,
)
from ati_shared_sdk.common.options.models import EconomicLeg


def original_legs():
    fixture = json.loads((Path(__file__).parent / "fixtures/golden-lifecycle.json").read_text())
    return [EconomicLeg.model_validate(item) for item in fixture["selection"]["legs"]]


def inputs_for(legs, at="2026-10-05T14:00:00Z"):
    return ModelResearchInputs.model_validate(dict(
        underlying_quote=dict(underlying="SPY", bid="599.99", ask="600.01", as_of=at, source="SYNTHETIC_DECLARED_RESEARCH"),
        valuations=[dict(contract=leg.contract.model_dump(mode="json"), underlying_price="600", valuation_at=at,
            target_at=at, last_trade_at="2026-10-09T20:00:00Z", sigma="0.2", iv_source="SYNTHETIC_DECLARED_IV",
            iv_as_of=at, rate_curve=[dict(tenor_seconds=31536000, zero_rate="0.03")], curve_as_of=at,
            curve_version="synthetic-rate-1", dividends=[], dividend_coverage_complete=True,
            dividend_coverage_from=at, dividend_coverage_to="2026-10-09T20:00:00Z", dividend_version="synthetic-dividend-1",
            calendar_version="synthetic-calendar-1", tolerance=dict(net_tick="0.01", risk_budget_cash="1000", contract_quantity=2),
            compute_greeks=False) for leg in legs],
        threshold=dict(level="600", direction="AT_OR_ABOVE", valid_from=at, valid_until="2026-10-08T14:00:00Z"),
        profit_cap=dict(target_prices=["603"], iv_shift_decimal="0", minimum_profit_cash="10",
                        round_trip_fee_bound_cash="4", exit_spread_bound_cash="2")))


def test_original_total_group_profit_cap_and_adverse_half_spreads():
    legs = original_legs()
    long_id, short_id = [leg.contract.contract_id for leg in legs]
    t03 = threshold_limit(legs, {long_id:"4.235", short_id:"2.965"}, {long_id:"0.1", short_id:"0.1"},
                          adverse_buffer="0.03", net_tick="0.05", maximum_signed_debit="3")
    assert t03 == dict(model_signed_debit="1.27", adverse_half_spread="0.1", entry_signed_limit="1.4")
    terms = TargetProfitCap(target_prices=["603"], iv_shift_decimal="0", minimum_profit_cash="100",
                            round_trip_fee_bound_cash="10", exit_spread_bound_cash="20")
    t05 = profit_cap_limit(legs, {long_id:"4.6", short_id:"1"}, groups=2, terms=terms,
                          net_tick="0.05", maximum_signed_debit="3.1")
    assert t05["target_liquidation_cash"] == "700"
    assert t05["maximum_entry_cash"] == "590" and t05["entry_signed_limit"] == "2.95"
    impossible = terms.model_copy(update=dict(minimum_profit_cash="900"))
    with pytest.raises(OptionDomainError, match="TARGET_PRICE_INFEASIBLE"):
        profit_cap_limit(legs, {long_id:"4.6", short_id:"1"}, groups=2, terms=impossible,
                         net_tick="0.05", maximum_signed_debit="3.1")


def test_original_basket_american_prices_feed_research_proposals_without_authority():
    legs = original_legs()
    inputs = inputs_for(legs)
    result = calculate_research_proposals(legs, inputs, valuation_at="2026-10-05T14:00:00Z",
        target_at="2026-10-08T14:00:00Z", groups=2, net_tick="0.01", maximum_signed_debit="4.5",
        adverse_buffer="0.03", spreads={leg.contract.contract_id:"0.1" for leg in legs}, max_age_ms=3000, max_leg_skew_ms=1000)
    assert not result["execution_authority"] and result["input_basis"] == "DECLARED_RESEARCH_INPUTS"
    assert all(layer["model_price"] is not None for layer in result["price_layers"])
    t03, t05 = result["variants"]
    assert t03["trigger_met"] and t03["calculation_available"] and t05["calculation_available"], result
    for variant in (t03, t05):
        assert variant["spec"] is None and not variant["available"] and variant["research_only"]
        assert variant["reason_codes"] == []
        assert Decimal(variant["entry_signed_limit"]) % Decimal("0.01") == 0
    assert t05["scenarios"][0]["target_at"] == "2026-10-08T14:00:00Z"


def test_retained_model_arithmetic_cache_keeps_complete_inputs_and_independent_results():
    from ati_shared_sdk.common.options.model_pricing import _cached_proposals, _calculate_research_proposals
    legs = original_legs()
    inputs = inputs_for(legs)
    args = dict(valuation_at="2026-10-05T14:00:00Z", target_at="2026-10-08T14:00:00Z",
        groups=2, net_tick="0.01", maximum_signed_debit="4.5", adverse_buffer="0.03",
        spreads={leg.contract.contract_id:"0.1" for leg in legs}, max_age_ms=3000,
        max_leg_skew_ms=1000, total_fee_bound_cash="4")
    _cached_proposals.cache_clear()
    expected = _calculate_research_proposals(legs, inputs, **args)
    first = calculate_research_proposals(legs, inputs, **args)
    assert first == expected
    first['variants'][0]['calculation']['entry_signed_limit'] = '999'
    assert calculate_research_proposals(legs, inputs, **args) == expected
    assert _cached_proposals.cache_info().hits == 1
    # Every change must be recalculated, including report fees, observation
    # clock, tolerance, quantity and source provenance, not just quoted prices.
    for changes in ({'total_fee_bound_cash':'5'}, {'max_age_ms':2999}, {'groups':1},
            {'valuation_at':'2026-10-05T14:00:00.001Z'}, {'target_at':'2026-10-08T14:00:01Z'}):
        changed = {**args, **changes}
        assert calculate_research_proposals(legs, inputs, **changed) == _calculate_research_proposals(legs, inputs, **changed)
    revised = inputs.model_copy(update={'valuations':[item.model_copy(update={'curve_version':'revision-2'})
        for item in inputs.valuations]})
    assert calculate_research_proposals(legs, revised, **args) == _calculate_research_proposals(legs, revised, **args)
    assert _cached_proposals.cache_info().misses == 7


def test_model_arithmetic_cache_preserves_quote_time_boundaries():
    from ati_shared_sdk.common.options.model_pricing import _cached_proposals
    legs = original_legs()
    args = dict(target_at="2026-10-08T14:00:00Z", groups=2, net_tick="0.01",
        maximum_signed_debit="4.5", adverse_buffer="0.03",
        spreads={leg.contract.contract_id:"0.1" for leg in legs}, max_age_ms=3000, max_leg_skew_ms=1000)
    _cached_proposals.cache_clear()
    calculate_research_proposals(legs, inputs_for(legs), valuation_at="2026-10-05T14:00:00Z", **args)
    with pytest.raises(OptionDomainError, match='UNDERLYING_QUOTE_STALE'):
        calculate_research_proposals(legs, inputs_for(legs), valuation_at="2026-10-05T14:00:03.001Z", **args)
