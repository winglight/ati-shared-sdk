from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from ati_shared_sdk.common.options.canonical import digest, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.economics import (
    account_identity, conservative_limit, execution_legs, expiry_risk,
    order_cashflow, portfolio_greeks, quote_value, session_deadlines,
    signed_net, split_inventory, quote_boundary_limit,
)
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import EconomicLeg, ExecutionTarget, Quote

NOW = utc_datetime("2026-10-05T14:00:01Z")
SOURCES = frozenset({("ALPACA", "OPRA")})


def leg(golden, *, name, underlying="SPY", right="C", strike="600", ratio=1):
    contract = deepcopy(golden["selection"]["legs"][0]["contract"])
    contract.update(underlying=underlying, right=right, strike=strike)
    contract["contract_id"] = "opt_" + content_hash("CanonicalContract", contract)
    return EconomicLeg(leg_id=name, contract=contract, ratio=ratio)


def quote(leg, *, bid="2.3", ask="2.4", **overrides):
    payload = dict(contract_id=leg.contract.contract_id, bid=bid, ask=ask,
        bid_size=10, ask_size=10, as_of="2026-10-05T14:00:00Z", received_at="2026-10-05T14:00:00.1Z",
        provider="ALPACA", feed="OPRA", quality="EXECUTABLE", delta="0.5", gamma="0.01",
        vega_per_vol_point="0.1", theta_per_day="-0.03", iv_decimal="0.2",
        greeks_source="provider-model-1", greeks_as_of="2026-10-05T14:00:00Z", oi=1000, oi_date="2026-10-02")
    payload.update(overrides)
    return Quote.model_validate(payload)


def spy(golden):
    return [EconomicLeg.model_validate(value) for value in golden["selection"]["legs"]]


@pytest.mark.parametrize('purpose', ['ENTRY', 'LIQUIDATION'])
@pytest.mark.parametrize('provider', ['ALPACA', 'provider-v3'])
@pytest.mark.parametrize('environment', ['PAPER', 'LIVE'])
def test_adapter_reference_pricing_uses_same_rules_in_all_account_environments(golden, purpose, provider, environment):
    legs = spy(golden)
    quotes = [quote(item, provider=provider, feed='INDICATIVE', quality='RESEARCH_ONLY', reference_pricing_allowed=True) for item in legs]
    target = ExecutionTarget.model_validate({**golden['plan']['spec']['execution_target'],
        'broker':provider, 'environment':environment})
    args = dict(now=NOW, purpose=purpose, allowed_sources=frozenset({(provider,'INDICATIVE')}))
    priced = quote_value(legs, quotes, execution_target=target, **args)
    assert priced.value is not None and not priced.reasons
    assert all(q.quality == 'RESEARCH_ONLY' and q.feed == 'INDICATIVE' for q in quotes)
    assert set(priced.warnings) == {f'INDICATIVE_REFERENCE:{leg.leg_id}' for leg in legs}
    for context in [None, target.model_copy(update={'broker':'IBKR'})]:
        rejected = quote_value(legs, quotes, execution_target=context, **args)
        assert rejected.value is None and any(r.startswith('QUOTE_NOT_EXECUTABLE') for r in rejected.reasons)
    for changes, reason in [({'as_of':'2026-10-05T13:59:00Z'},'QUOTE_STALE'),
            ({'bid_size':None},'QUOTE_SIZE_MISSING'), ({'bid':'3','ask':'2'},'QUOTE_CROSSED'),
            ({'reference_pricing_allowed':None},'QUOTE_NOT_EXECUTABLE'),
            ({'feed':'DELAYED'},'QUOTE_NOT_EXECUTABLE'), ({'feed':'FROZEN'},'QUOTE_NOT_EXECUTABLE')]:
        changed = [quote(item, provider=provider, feed='INDICATIVE', quality='RESEARCH_ONLY', reference_pricing_allowed=True).model_copy(update=changes) for item in legs]
        rejected = quote_value(legs, changed, execution_target=target, **args)
        assert rejected.value is None and any(r.startswith(reason) for r in rejected.reasons)


def credit(golden):
    return [leg(golden, name="short550", underlying="QQQ", right="P", strike="550", ratio=-1),
            leg(golden, name="long545", underlying="QQQ", right="P", strike="545", ratio=1)]


def test_signed_debit_and_credit_cashflows(golden):
    debit = spy(golden)
    credit_legs = credit(golden)
    assert signed_net(debit, dict(zip([l.contract.contract_id for l in debit], ["2.4", "1.1"]))) == Decimal("1.3")
    assert order_cashflow("1.3", 2) == -260
    assert order_cashflow("-1.7", 2) == 340
    assert signed_net(credit_legs, dict(zip([l.contract.contract_id for l in credit_legs], ["2.5", "1.3"]))) == Decimal("-1.2")
    assert order_cashflow("-1.2", 1) == 120
    assert order_cashflow("0.6", 1) == -60


@pytest.mark.parametrize("credit_case", [False, True])
def test_open_close_intents_reverse_exactly_once(golden, credit_case):
    legs = credit(golden) if credit_case else spy(golden)
    opened, closed = execution_legs(legs, "OPEN"), execution_legs(legs, "CLOSE")
    for original, entry, close in zip(legs, opened, closed):
        assert entry.side == ("BUY" if original.ratio > 0 else "SELL")
        assert close.side != entry.side
        assert entry.position_intent == entry.side + "_TO_OPEN"
        assert close.position_intent == close.side + "_TO_CLOSE"
        assert entry.ratio_qty == close.ratio_qty == abs(original.ratio)


def test_piecewise_max_loss_including_fees_and_unbounded_tail(golden):
    assert expiry_risk(spy(golden), entry_signed_price="1.3", groups=2, total_fee_bound_cash="5.2").max_loss_cash == Decimal("265.2")
    assert expiry_risk(credit(golden), entry_signed_price="-1.2", groups=1).max_loss_cash == 380
    short_call = [leg(golden, name="naked", ratio=-1)]
    risk = expiry_risk(short_call, entry_signed_price="-2", groups=1)
    assert risk.unbounded and risk.max_loss_cash is None
    long_put = [leg(golden, name="put", right="P")]
    assert expiry_risk(long_put, entry_signed_price="2", groups=1).max_loss_cash == 200


def test_ratio_butterfly_quantity_and_cash(golden):
    legs = [leg(golden, name="a", strike="595"), leg(golden, name="b", strike="600", ratio=-2),
            leg(golden, name="c", strike="605")]
    assert [l.ratio_qty for l in execution_legs(legs, "OPEN")] == [1, 2, 1]
    assert expiry_risk(legs, entry_signed_price="0.5", groups=3).max_loss_cash == 150
    matched = split_inventory(legs, {"a": 3, "b": -7, "c": 3})
    assert matched.matched_groups == 3
    assert matched.residual == {"b": -1}


@pytest.mark.parametrize("actual,groups,residual", [
    ({"long600": 1, "short605": -1}, 1, {}),
    ({"long600": 1, "short605": -2}, 1, {"short605": -1}),
    ({"long600": 0, "short605": -1}, 0, {"short605": -1}),
    ({"long600": -1, "short605": -1}, 0, {"long600": -1, "short605": -1}),
    ({}, 0, {}),
])
def test_actual_inventory_never_fabricates_missing_legs(golden, actual, groups, residual):
    result = split_inventory(spy(golden), actual)
    assert result.matched_groups == groups and result.residual == residual


def test_quotes_use_ask_for_entry_long_and_bid_for_liquidation(golden):
    legs = spy(golden)
    quotes = [quote(legs[0]), quote(legs[1], bid="1.1", ask="1.2")]
    assert quote_value(legs, quotes, now=NOW, purpose="ENTRY", allowed_sources=SOURCES).value == Decimal("1.3")
    assert quote_value(legs, quotes, now=NOW, purpose="LIQUIDATION", allowed_sources=SOURCES).value == Decimal("1.1")


@pytest.mark.parametrize("overrides,reason", [
    ({"bid": None}, "QUOTE_MISSING"), ({"bid": "2.5"}, "QUOTE_CROSSED"),
    ({"as_of": "2026-10-05T13:59:57Z"}, "QUOTE_STALE"),
    ({"as_of": "2026-10-05T14:00:02Z"}, "QUOTE_FUTURE"),
    ({"bid_size": None}, "QUOTE_SIZE_MISSING"), ({"ask_size": 0}, "QUOTE_SIZE_MISSING"),
    ({"feed": "INDICATIVE"}, "QUOTE_NOT_EXECUTABLE"),
    ({"provider": "SYNTHETIC"}, "QUOTE_NOT_EXECUTABLE"),
    ({"quality": "RESEARCH_ONLY"}, "QUOTE_NOT_EXECUTABLE"),
    ({"bid": "0"}, "ZERO_BID"),
])
def test_bad_quote_never_becomes_executable(golden, overrides, reason):
    legs = spy(golden)
    result = quote_value(legs, [quote(legs[0], **overrides), quote(legs[1])], now=NOW,
                         purpose="ENTRY", allowed_sources=SOURCES)
    assert result.value is None
    assert any(item.startswith(reason) for item in result.reasons)


def test_zero_bid_can_value_existing_long_conservatively(golden):
    legs = [leg(golden, name="long")]
    result = quote_value(legs, [quote(legs[0], bid="0", bid_size=0)], now=NOW,
                         purpose="LIQUIDATION", allowed_sources=SOURCES)
    assert result.value == 0 and result.warnings == ("ZERO_BID:long",)


def test_skew_missing_and_mixed_sources_fail_closed(golden):
    legs = spy(golden)
    mixed = [quote(legs[0]), quote(legs[1], provider="IBKR", as_of="2026-10-05T13:59:58Z")]
    result = quote_value(legs, mixed, now=NOW, purpose="ENTRY", allowed_sources=SOURCES | {("IBKR", "OPRA")})
    assert result.value is None
    assert "QUOTE_LEG_SKEW" in result.reasons and "QUOTE_SOURCE_MISMATCH" in result.reasons
    missing = quote_value(legs, mixed[:1], now=NOW, purpose="ENTRY", allowed_sources=SOURCES)
    assert "QUOTE_MISSING:short605" in missing.reasons


def test_greeks_use_actual_quantity_multiplier_and_explicit_units(golden):
    legs = spy(golden)
    quotes = [quote(legs[0]), quote(legs[1], delta="0.3", gamma="0.005", vega_per_vol_point="0.05", theta_per_day="-0.02")]
    result = portfolio_greeks(legs, {"long600": 2, "short605": -2}, quotes, now=NOW)
    assert (result.delta_shares, result.gamma_shares_per_dollar, result.vega_cash_per_vol_point, result.theta_cash_per_day) == (40, 1, 10, -2)
    quotes[1] = quote(legs[1], greeks_source="another-model")
    with pytest.raises(OptionDomainError, match="GREEKS_SOURCE_MISMATCH"):
        portfolio_greeks(legs, {"long600": 2, "short605": -2}, quotes, now=NOW)
    quotes[1] = quote(legs[1], delta=None)
    with pytest.raises(OptionDomainError, match="GREEKS_MISSING"):
        portfolio_greeks(legs, {"long600": 2, "short605": -2}, quotes, now=NOW)


@pytest.mark.parametrize("price,expected", [("1.23", "1.2"), ("-1.23", "-1.25"), ("0", "0")])
def test_tick_rounding_is_conservative_for_debits_and_credits(price, expected):
    assert conservative_limit(price, "0.05") == Decimal(expected)


def test_t01_buffer_is_applied_once_to_the_signed_limit():
    assert quote_boundary_limit("1.23", adverse_buffer="0.05", certified_net_tick="0.05") == Decimal("1.25")
    assert quote_boundary_limit("-1.23", adverse_buffer="0.05", certified_net_tick="0.05") == Decimal("-1.2")


def test_account_identity_does_not_change_with_profile_or_generation(golden):
    target = golden["plan"]["spec"]["execution_target"]
    original = account_identity(ExecutionTarget.model_validate(target))
    assert original == digest([target["broker"], target["environment"], target["account_id"]])
    target.update(profile_id="alternate", expected_generation=42)
    assert original == account_identity(ExecutionTarget.model_validate(target))
    target["environment"] = "LIVE"
    assert original != account_identity(ExecutionTarget.model_validate(target))


@pytest.mark.parametrize("day,opening,closing", [
    ("2026-07-02", "13:30", "17:00"),  # Supplied half-day evidence, not a runtime calendar assumption.
    ("2026-03-06", "14:30", "21:00"), ("2026-03-09", "13:30", "20:00"),
])
def test_calendar_intersection_respects_supplied_half_days_and_dst(day, opening, closing):
    start = utc_datetime(f"{day}T{opening}:00Z")
    end = utc_datetime(f"{day}T{closing}:00Z")
    result = session_deadlines(session_open=start, session_close=end, broker_cutoff=end, last_trade_at=end)
    assert result.trade_date == day
    assert (end - result.due_at).total_seconds() == 900
    assert (result.due_at - result.entry_deadline).total_seconds() == 900


def test_missing_calendar_and_ended_window_do_not_guess_a_deadline():
    with pytest.raises(OptionDomainError, match="CALENDAR_INCOMPLETE"):
        session_deadlines(session_open=NOW, session_close=NOW, broker_cutoff=None, last_trade_at=NOW)
    with pytest.raises(OptionDomainError, match="ENTRY_WINDOW_CLOSED"):
        session_deadlines(session_open=NOW, session_close=NOW, broker_cutoff=NOW, last_trade_at=NOW)


def test_cash_arithmetic_is_independent_of_process_decimal_context():
    with localcontext() as ctx:
        ctx.prec = 6
        assert order_cashflow("12345678901234567890.123456789012", 2) == Decimal("-2469135780246913578024.6913578024")


def test_actual_inventory_uses_owned_direction_and_needs_no_quote_for_flat_legs(golden):
    legs = spy(golden)
    actual = {legs[0].leg_id: 3, legs[1].leg_id: 0}
    result = quote_value(legs, [quote(legs[0])], now=NOW, purpose='LIQUIDATION', actual=actual, allowed_sources=SOURCES)
    assert result.value == Decimal('6.9') and not result.reasons
    actual[legs[0].leg_id] = -3
    assert quote_value(legs, [quote(legs[0])], now=NOW, purpose='LIQUIDATION', actual=actual, allowed_sources=SOURCES).value == Decimal('-7.2')
    assert quote_value(legs, [quote(legs[0],quality='STALE')], now=NOW, purpose='LIQUIDATION', actual=actual, allowed_sources=SOURCES).value is None
