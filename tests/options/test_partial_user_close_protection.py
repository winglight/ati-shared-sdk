from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.canonical import decimal_string, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.economics import liquidation_has_depth
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.models import OptionExitPolicy
from ati_shared_sdk.common.options.protection import evaluate_protection, partial_user_close_pending
from ati_shared_sdk.common.options.profit_target_trail import ProfitTargetTrail
from tests.options.test_zero_net_close_boundary import scenario


def pending_exit(*, trail=False):
    now, details = scenario(single=True)
    leg = details.spec.legs[0].leg_id
    raw = details.spec.exit_policy.model_dump(mode="json")
    raw.update(take_profit_value="2.15", trailing_enabled=trail,
        trailing_activation_profit="0.10" if trail else None, trailing_distance="0.20" if trail else None,
        rule=dict(mode="trailLeg" if trail else "any", keep_take_profit=True,
            underlying_direction=None, underlying_stop=None,
            leg_prices=[dict(leg_id=leg, entry="1.8", stop="1.40", take_profit="2.15")]))
    details.exit_policy_override = OptionExitPolicy.model_validate(raw)
    details.close_reason, details.requested_groups = "USER", 1
    details.leg_stops, details.leg_targets = {leg: "1.62"}, {}
    details.health_reasons, details.trailing_active = [], trail
    details.effective_due_at = details.underlying_stop = None
    return now, details


def bbo(details, now, bid, *, bid_size=10):
    raw = details.market_evidence.model_dump(mode="json", exclude={"snapshot_hash"})
    raw.update(observed_at=utc_string(now), expires_at=utc_string(now + timedelta(seconds=3)))
    raw["quotes"][0].update(bid=decimal_string(Decimal(bid)), ask=decimal_string(Decimal(bid) + Decimal("0.01")),
        bid_size=bid_size, as_of=utc_string(now), received_at=utc_string(now))
    return OptionMarketEvidence(**raw, snapshot_hash=digest(raw))


def test_after_target_trail_uses_actual_entry_r_and_preserves_priorities():
    now, details = pending_exit()
    details.active_close_intent_id = details.close_reason = None
    details.session = details.session.model_copy(update={'effective_stop_value': '1.40', 'highwater_value': '9'})
    details.spec = details.spec.model_copy(update={'exit_policy': details.spec.exit_policy.model_copy(
        update={'initial_stop_value': '1.40'})})
    leg_id = details.spec.legs[0].leg_id
    details.orders_evidence.opening_fills = [SimpleNamespace(is_bust=False, leg_id=leg_id, contracts=2, price='1.80')]

    def evaluate(bid, instant=now):
        return evaluate_protection(details, bbo(details, instant, bid), now=instant)[0]

    assert evaluate('2.15').reason == 'TAKE_PROFIT'
    details.profit_target_trail = ProfitTargetTrail(enabled=True)
    assert evaluate('1.61').reason == 'STOP'
    assert evaluate('2.14').state.profit_target_trail is None
    active = evaluate('2.20').state.profit_target_trail
    assert (active.peak, active.distance, active.stop) == ('2.2', '0.7', '1.5')
    details.profit_target_trail = active
    later = now + timedelta(seconds=1)
    active = evaluate('3.00', later).state.profit_target_trail
    assert active.stop == '2.3'
    details.profit_target_trail = active
    assert evaluate('2.50').action == 'RECONCILE'  # Out-of-order quote.
    assert evaluate('2.50', later).state.profit_target_trail.stop == '2.3'
    assert evaluate('2.29', later).reason == 'STOP'
    assert evaluate_protection(details, None, now=later, global_halt=True)[0].reason == 'GLOBAL_HALT'
    assert evaluate_protection(details, None, now=utc_datetime(details.spec.exit_policy.due_at))[0].reason == 'DUE_AT'
    details.profit_target_trail = ProfitTargetTrail(enabled=False, stop=active.stop)
    details.session = details.session.model_copy(update={'effective_stop_value': active.stop})
    assert evaluate('2.29', later).reason == 'STOP'
    assert evaluate('2.90', later).reason == 'TAKE_PROFIT'


@pytest.mark.parametrize("after_target", [False, True])
def test_thin_bid_cannot_trigger_profit_or_advance_the_after_target_trail(after_target):
    now, details = pending_exit()
    details.active_close_intent_id = details.close_reason = None
    details.session = details.session.model_copy(update={'effective_stop_value': '1.4', 'highwater_value': '2'})
    details.spec = details.spec.model_copy(update={'exit_policy': details.spec.exit_policy.model_copy(
        update={'initial_stop_value': '1.4'})})
    leg = details.spec.legs[0].leg_id
    details.orders_evidence.opening_fills = [SimpleNamespace(is_bust=False, leg_id=leg, contracts=2, price='1.8')]
    if after_target:
        details.profit_target_trail = ProfitTargetTrail(enabled=True)

    thin, _, _, reasons = evaluate_protection(details, bbo(details, now, '2.6', bid_size=1), now=now)
    assert thin.action == 'HOLD' and thin.state.highwater == Decimal('2')
    assert thin.state.profit_target_trail is None
    assert 'PROFIT_QUOTE_DEPTH_INSUFFICIENT' in reasons

    full, *_ = evaluate_protection(details, bbo(details, now, '2.6', bid_size=2), now=now)
    if after_target:
        assert full.state.profit_target_trail.peak == '2.6'
        details.profit_target_trail = full.state.profit_target_trail
        details.session = details.session.model_copy(update={
            'effective_stop_value': full.state.profit_target_trail.stop, 'highwater_value': '2.6'})
        later = now + timedelta(milliseconds=1)
        spike, *_ = evaluate_protection(details, bbo(details, later, '3.8', bid_size=1), now=later)
        assert spike.state.highwater == Decimal('2.6')
        assert spike.state.effective_stop == full.state.effective_stop
        assert spike.state.profit_target_trail is None
    else:
        assert full.reason == 'TAKE_PROFIT'

    stop, *_ = evaluate_protection(details, bbo(details, now, '1.55', bid_size=1), now=now)
    assert stop.reason == 'STOP'


def test_profit_depth_uses_the_owned_quantity_and_the_closing_side_of_each_leg():
    _, details = scenario()
    long, short = details.spec.legs
    long_quote, short_quote = details.market_evidence.quotes
    actual = {long.leg_id: 2, short.leg_id: -3}
    short_quote = short_quote.model_copy(update={'bid_size': 99, 'ask_size': 2})
    assert not liquidation_has_depth(details.spec.legs, [long_quote, short_quote], actual)
    actual[short.leg_id] = -2
    assert liquidation_has_depth(details.spec.legs, [long_quote, short_quote], actual)


@pytest.mark.parametrize(("bid", "expected"), [("1.56", "STOP"), ("2.16", "TAKE_PROFIT")])
def test_partial_user_close_leaves_remaining_owned_group_protected(bid, expected):
    now, details = pending_exit()
    assert partial_user_close_pending(details)
    decision, value, _, reasons = evaluate_protection(details, bbo(details, now, bid), now=now)
    assert (decision.action, decision.reason, Decimal(value), reasons) == ("CLOSE", expected, Decimal(bid), [])


def test_trail_advances_while_partial_user_close_waits_and_protects_its_remainder():
    now, details = pending_exit(trail=True)
    leg = details.spec.legs[0].leg_id
    decision, *_ = evaluate_protection(details, bbo(details, now, "1.95"), now=now)
    assert decision.reason == "MANUAL_CLOSE" and decision.state.leg_stops[leg] == Decimal("1.75")
    details.leg_stops[leg] = str(decision.state.leg_stops[leg])
    later = now + timedelta(seconds=1)
    decision, *_ = evaluate_protection(details, bbo(details, later, "1.72"), now=later)
    assert decision.reason == "STOP" and decision.state.leg_stops[leg] == Decimal("1.75")


@pytest.mark.parametrize("remaining,requested", [(2, None), (2, 2), (1, 1)])
def test_user_close_for_all_currently_owned_groups_keeps_manual_priority(remaining, requested):
    now, details = pending_exit()
    details.requested_groups = requested
    held = details.session.actual_legs[0].model_copy(update={"signed_contracts": remaining})
    details.session = details.session.model_copy(update={"actual_legs": [held]})
    assert not partial_user_close_pending(details)
    decision, *_ = evaluate_protection(details, bbo(details, now, "1.56"), now=now)
    assert decision.reason == "MANUAL_CLOSE"


def test_partial_quantity_uses_matched_groups_and_leaves_residual_review_in_place():
    _, details = scenario()
    long, short = details.spec.legs
    details.spec = details.spec.model_copy(update={"legs": [long.model_copy(update={"ratio": 2}), short]})
    owned_long, owned_short = details.session.actual_legs
    owned_long = owned_long.model_copy(update={"signed_contracts": 4})
    details.session = details.session.model_copy(update={"actual_legs": [owned_long, owned_short]})
    details.close_reason, details.requested_groups, details.health_reasons = "USER", 1, []
    assert partial_user_close_pending(details)
    details.health_reasons = ["DELIVERY_REVIEW"]
    assert not partial_user_close_pending(details)
    details.health_reasons = []
    extra_long = owned_long.model_copy(update={"signed_contracts": 5})
    details.session = details.session.model_copy(update={"actual_legs": [extra_long, owned_short]})
    assert not partial_user_close_pending(details)


def test_missing_or_stale_quotes_preserve_original_manual_close_and_stop():
    now, details = pending_exit(trail=True)
    for market in (None, bbo(details, now - timedelta(seconds=4), "1.56")):
        decision, value, _, reasons = evaluate_protection(details, market, now=now)
        assert (decision.action, decision.reason, value) == ("CLOSE", "MANUAL_CLOSE", None)
        assert decision.state.leg_stops == {details.spec.legs[0].leg_id: Decimal("1.62")}
        assert "MARKET_DATA_UNAVAILABLE" in reasons


def test_time_and_emergency_supersede_partial_manual_close_even_without_prices():
    now, details = pending_exit()
    assert evaluate_protection(details, None, now=utc_datetime(details.spec.exit_policy.due_at))[0].reason == "DUE_AT"
    assert evaluate_protection(details, None, now=now, global_halt=True)[0].reason == "GLOBAL_HALT"


def test_selected_leg_user_close_keeps_its_own_evaluation_and_quote_requirements():
    now, details = pending_exit()
    details.selected_leg_ids = [details.spec.legs[0].leg_id]
    details.managed_leg_exits = True
    assert not partial_user_close_pending(details)
    assert evaluate_protection(details, None, now=now)[0].action == "RECONCILE"
    assert evaluate_protection(details, bbo(details, now, "1.80"), now=now)[0].reason == "MANUAL_CLOSE"
    assert evaluate_protection(details, bbo(details, now, "1.56"), now=now)[0].reason == "STOP"
