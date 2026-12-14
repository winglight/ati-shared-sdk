"""Synthetic held lots and native BBO; no broker certification or actual send."""
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import Mock

import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options_capabilities import OptionCapability, OptionShapeCapability
from ati_shared_sdk.common.options.canonical import decimal_string, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.close_authorization import build_close_authorization
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence, OptionMarketQuery
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionExitPolicy, ProtectionSession, Quote
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchApproval
from ati_shared_sdk.common.options.protection import evaluate_protection
from ati_shared_sdk.common.options.trail_mode import change_trail_mode


def scenario(*, zero_supported=False, single=False, tick='0.01'):
    golden=json.loads((Path(__file__).parent/'fixtures/golden-lifecycle.json').read_text())
    spec=OptionExecutionSpec.model_validate(golden['plan']['spec'])
    spec=spec.model_copy(update={'exit_policy':spec.exit_policy.model_copy(update={'max_exit_slippage':'0'})})
    if single:spec=spec.model_copy(update={'legs':spec.legs[:1],'bindings':spec.bindings[:1]})
    now=utc_datetime(spec.entry_policy.valid_from)+timedelta(seconds=1)
    state=ProtectionSession.model_validate({**golden['protection_at_prepare'],
        'plan_hash':content_hash('OptionExecutionSpec',spec.model_dump(mode='json')),
        'status':'EXIT_REQUESTED','lease_expires_at':utc_string(now+timedelta(seconds=15)),
        'actual_legs':[dict(leg_id=l.leg_id,signed_contracts=spec.groups*l.ratio) for l in spec.legs]})
    lots=[N(lot_id='synthetic-'+l.leg_id,leg_id=l.leg_id,signed_remaining_contracts=spec.groups*l.ratio,
        reserved_close_contracts=0,contract_id=l.contract.contract_id) for l in spec.legs]
    ownership=N(complete=True,as_of=utc_string(now),lots=lots,quality_reasons=[],unresolved_order_refs=[])
    observation=N(execution_target=spec.execution_target,positions_complete=True,lifecycle_events=[],
        positions=[N(contract=leg.contract,signed_contracts=spec.groups*leg.ratio) for leg in spec.legs])
    query=OptionMarketQuery(context=spec.execution_target,legs=spec.legs,bindings=spec.bindings,
        purpose='PROTECTION',max_age_ms=3000,max_leg_skew_ms=1000)
    # The vertical has equal long bid / short ask; the single has a zero bid.
    quotes=[Quote(**{**dict.fromkeys(Quote.model_fields), **dict(contract_id=l.contract.contract_id,bid='0' if single else '1',
        ask='0.01' if single else '1',bid_size=10,ask_size=10,as_of=utc_string(now),
        received_at=utc_string(now),provider=spec.execution_target.broker,feed='OPRA',
        quality='EXECUTABLE',reference_pricing_allowed=False)}) for l in spec.legs]
    shape=OptionShapeCapability('LONG_CALL' if single else 'CALL_CREDIT_VERTICAL','NATIVE',
        OptionCapability('FIXTURE_VERIFIED',(),()),len(spec.legs),1,tick,zero_supported,not single,False,False)
    # Closing the fixture debit vertical uses the opposite native structure.
    from ati_shared_sdk.common.options.residual import execution_structure
    shape=OptionShapeCapability(execution_structure(spec.legs,closing=True),'NATIVE',shape.capability,
        shape.max_legs,shape.max_ratio,shape.net_tick,shape.zero_net_price,shape.native_combo,False,False)
    body=dict(query=query.model_dump(mode='json'),snapshot_id='synthetic-zero-bbo',feed='OPRA',
        quotes=[q.model_dump(mode='json') for q in quotes],missing_contract_ids=[],observed_at=utc_string(now),
        expires_at=utc_string(now+timedelta(seconds=3)),capability_revision='synthetic-shape',
        capability_status='FIXTURE_VERIFIED',executable=True,quality_reasons=[],execution_shape=dataclass_to_payload(shape))
    market=OptionMarketEvidence(**body,snapshot_hash=digest(body))
    details=N(spec=spec,session=state,active_close_intent_id='synthetic-close',requested_groups=None,
        residual_exit=False,recovery=None,replacement_receipt=None,market_evidence=market,
        account_evidence=N(complete=True,require_fresh=Mock(),ownership=ownership,observation=observation,
            unallocated_lifecycle=[]),
        orders_evidence=N(ownership=ownership,groups=[],lots=lots,query=N(context=spec.execution_target),financial_sequence=1,opening_fills=[]))
    return now,details


def authorize(now,details):
    return build_close_authorization(details,now=now,group_id='synthetic-successor',
        command_id='synthetic-command',permit_id='synthetic-permit')


@pytest.mark.parametrize('tick',['0.01','0.05'])
def test_unsupported_zero_combo_uses_only_a_favorable_certified_tick(tick):
    now,details=scenario(tick=tick)
    original=details.spec.model_dump(mode='json')
    authority=authorize(now,details)
    assert authority.command.order_group.signed_limit == '-'+tick
    assert len(authority.command.order_group.legs)==2
    assert authority.command.order_group.action=='CLOSE'
    assert all(l.position_intent.endswith('_TO_CLOSE') for l in authority.command.order_group.legs)
    assert sum(a.contracts for a in authority.command.closing_lot_allocations)==details.spec.groups*2
    assert details.spec.model_dump(mode='json')==original
    assert details.market_evidence.execution_shape['zero_net_price'] is False


def test_certified_zero_route_keeps_zero_and_does_not_require_a_credit():
    now,details=scenario(zero_supported=True)
    assert authorize(now,details).command.order_group.signed_limit=='0'


def test_close_authority_refuses_an_older_quote_for_even_one_leg():
    now, details = scenario()
    contract = details.market_evidence.quotes[0].contract_id
    details.priced_quote_times = {contract: utc_string(now + timedelta(milliseconds=1))}
    with pytest.raises(OptionDomainError, match='EXIT_BLOCKED_PRICE'):
        authorize(now + timedelta(milliseconds=2), details)
    details.priced_quote_times[contract] = details.market_evidence.quotes[0].as_of
    assert authorize(now, details).command.quote_snapshot_hash == details.market_evidence.snapshot_hash


def test_confirmed_open_closes_using_only_its_orders_lots():
    now, details = scenario()
    details.account_evidence = None
    opening = N(order_group_id='original', intent_id='entry', action='OPEN', status='FILLED', reservation_id=None)
    details.orders_evidence.groups = [N(order_group=opening, active_close=False,
                                      progress_reasons=[], dispatch_attempted=True)]
    details.orders_evidence.ownership.unresolved_order_refs = ['unrelated']
    authority = authorize(now, details)
    assert sum(item.contracts for item in authority.command.closing_lot_allocations) == details.spec.groups * 2

    details.orders_evidence.ownership.unresolved_order_refs.append('original')
    with pytest.raises(OptionDomainError, match='ORDER_RECONCILIATION_REQUIRED'):
        authorize(now, details)


def test_unrelated_account_facts_do_not_block_owned_close():
    now, details = scenario()
    details.account_evidence.complete = False
    details.orders_evidence.ownership.complete = False
    details.orders_evidence.ownership.quality_reasons = ['ORDER_EVENTS_UNRESOLVED']
    details.orders_evidence.ownership.unresolved_order_refs = ['legacy-unrelated-order']
    details.account_evidence.ownership = N(lots=[*details.orders_evidence.ownership.lots,
        N(lot_id='unrelated', contract_id='expired-unrelated-contract', signed_remaining_contracts=1)])

    assert authorize(now, details).command.order_group.action == 'CLOSE'

    details.account_evidence.observation.positions[0].signed_contracts = 0
    assert authorize(now, details).command.order_group.action == 'CLOSE'
    details.account_evidence.require_fresh.assert_not_called()


@pytest.mark.parametrize(('next_long_bid', 'close_reason'), [('1.85', 'TAKE_PROFIT'), ('1.00', 'STOP')])
def test_copilot_trail_freezes_reanchors_and_closes_only_remaining_owned_lots(next_long_bid, close_reason):
    now, details = scenario()
    details.account_evidence = None
    base = details.spec.exit_policy.model_dump(mode='json')
    base['rule'] = dict(mode='any', underlying_direction=None, underlying_stop=None, keep_take_profit=True,
        leg_prices=[dict(leg_id='long600', entry='1', stop='0.65', take_profit='1.45'),
                    dict(leg_id='short605', entry='1', stop='1.35', take_profit='0.55')])
    details.exit_policy_override = OptionExitPolicy.model_validate(base)
    details.active_close_intent_id = details.close_reason = None
    details.health_reasons, details.leg_stops, details.leg_targets = [], {}, {}
    details.trailing_active, details.trail_revision, details.trail_mode = False, 0, None
    details.underlying_stop = details.effective_due_at = None
    # Two groups originally filled. One group remains after a partial exit.
    details.session = details.session.model_copy(update={'status': 'ARMED', 'actual_legs': [
        leg.model_copy(update={'signed_contracts': int(leg.signed_contracts / 2)}) for leg in details.session.actual_legs]})
    for lot in details.orders_evidence.lots:
        lot.signed_remaining_contracts = int(lot.signed_remaining_contracts / 2)
    details.orders_evidence.ownership.unresolved_order_refs = ['unrelated-order']
    old_market = details.market_evidence

    def evaluate(long, short, seconds):
        instant = now + timedelta(seconds=seconds)
        raw = old_market.model_dump(mode='json', exclude={'snapshot_hash'})
        raw.update(observed_at=utc_string(instant), expires_at=utc_string(instant+timedelta(seconds=3)))
        for row, price in zip(raw['quotes'], [long, short]):
            price = decimal_string(Decimal(price))
            row.update(bid=price, ask=price, as_of=utc_string(instant), received_at=utc_string(instant))
        market = OptionMarketEvidence(**raw, snapshot_hash=digest(raw))
        result, value, _, reasons = evaluate_protection(details, market, now=instant)
        if 'TRAIL_QUOTE_OUT_OF_ORDER' in reasons:
            assert value is None
        else:
            assert value is not None
            details.trail_mode = details.trail_mode.observed(market.quotes)
            details.leg_stops = {key: decimal_string(value) for key, value in result.state.leg_stops.items()}
            details.leg_targets = {key: decimal_string(value) for key, value in result.state.leg_targets.items()}
            details.market_evidence = market
        return result

    vars(details).update(change_trail_mode(details, enabled=True, quotes=old_market.quotes))
    assert details.trail_revision == 1
    assert evaluate('1.20', '0.90', 1).action == 'HOLD'
    assert {key: Decimal(value) for key, value in details.leg_stops.items()} == {
        'long600': Decimal('.85'), 'short605': Decimal('1.25')}
    assert {key: Decimal(value) for key, value in details.leg_targets.items()} == {
        'long600': Decimal('1.65'), 'short605': Decimal('.45')}
    active_levels = details.leg_stops, details.leg_targets
    vars(details).update(change_trail_mode(details, enabled=False, quotes=()))
    assert details.trail_revision == 2 and not details.trail_mode.enabled
    assert evaluate('1.15', '0.95', 2).action == 'HOLD'
    assert (details.leg_stops, details.leg_targets) == active_levels

    vars(details).update(change_trail_mode(details, enabled=True, quotes=details.market_evidence.quotes))
    assert details.trail_revision == 3
    assert details.trail_mode.distances['long600'].stop == '0.3'
    assert details.trail_mode.distances['long600'].target == '0.5'
    assert evaluate('0.10', '0.90', 1).action == 'RECONCILE'
    assert evaluate('1.30', '0.85', 3).action == 'HOLD'
    decision = evaluate(next_long_bid, '0.85', 4)
    assert (decision.action, decision.reason) == ('CLOSE', close_reason)
    details.session = details.session.model_copy(update={'status': 'EXIT_REQUESTED'})
    details.active_close_intent_id = 'trail-close'
    details.close_reason = decision.reason
    details.orders_evidence.ownership.as_of = utc_string(now+timedelta(seconds=4))
    command = authorize(now+timedelta(seconds=4), details).command
    assert command.order_group.groups == 1
    assert {item.lot_id: item.contracts for item in command.closing_lot_allocations} == {
        'synthetic-long600': 1, 'synthetic-short605': 1}


@pytest.mark.parametrize('single, zero_supported', [(True, False), (True, True), (False, True)])
def test_zero_sell_bid_preserves_the_exit_intent_until_a_bid_returns(single, zero_supported):
    now, details = scenario(single=single, zero_supported=zero_supported)
    original_intent = details.active_close_intent_id
    original_book = details.market_evidence.model_dump(mode='json', exclude={'snapshot_hash'})
    original_book['quotes'][0].update(bid='0', bid_size=0)
    details.market_evidence = OptionMarketEvidence(**original_book, snapshot_hash=digest(original_book))
    with pytest.raises(OptionDomainError, match='EXIT_BLOCKED_PRICE'):
        authorize(now, details)
    assert details.active_close_intent_id == original_intent
    assert details.session.active_close_group_id is None

    later = now + timedelta(milliseconds=100)
    original_book['quotes'][0].update(bid='0.01', bid_size=2, as_of=utc_string(later), received_at=utc_string(later))
    original_book['observed_at'] = utc_string(later)
    details.market_evidence = OptionMarketEvidence(**original_book, snapshot_hash=digest(original_book))
    resumed = authorize(later, details).command
    assert resumed.order_group.intent_id == original_intent
    assert resumed.order_group.groups == details.spec.groups


def test_buy_to_close_can_use_the_ask_when_its_bid_is_zero():
    now, details = scenario(zero_supported=True)
    book = details.market_evidence.model_dump(mode='json', exclude={'snapshot_hash'})
    book['quotes'][1].update(bid='0', bid_size=0)
    details.market_evidence = OptionMarketEvidence(**book, snapshot_hash=digest(book))
    assert authorize(now, details).command.order_group.signed_limit == '0'


def test_expired_source_cannot_be_replaced_with_a_conservative_price():
    now,details=scenario()
    details.orders_evidence.ownership.as_of = utc_string(now - timedelta(seconds=6))
    with pytest.raises(OptionDomainError, match='ORDERS_EVIDENCE_STALE'):
        authorize(now, details)
    details.orders_evidence.ownership.as_of = utc_string(now)
    with pytest.raises(OptionDomainError,match='EXIT_BLOCKED_PRICE'):authorize(now+timedelta(seconds=4),details)


def test_fixed_close_can_dispatch_after_pricing_quote_expiry_but_before_its_permit_expires():
    now, details = scenario()
    authority = authorize(now, details)
    assert authority.command.expires_at == authority.permit.expires_at == utc_string(now+timedelta(seconds=10))
    checked = now + timedelta(seconds=4)
    assert checked > utc_datetime(details.market_evidence.expires_at)
    approval = OptionDispatchApproval(command_hash=authority.command.payload_hash,
        guardian_instance_id=authority.guardian_instance_id, spec=details.spec, market=details.market_evidence,
        checked_at=utc_string(checked), valid_until=authority.permit.expires_at)
    approval.check(authority.command, checked)
    altered_quote = details.market_evidence.model_copy(update={'snapshot_hash':'0' * 64})
    with pytest.raises(OptionDomainError, match='DISPATCH_AUTHORIZATION_INVALID'):
        approval.model_copy(update={'market':altered_quote}).check(authority.command, checked)
    with pytest.raises(OptionDomainError, match='DISPATCH_AUTHORIZATION_EXPIRED'):
        approval.check(authority.command, now + timedelta(seconds=10))
    with pytest.raises(OptionDomainError, match='EXIT_BLOCKED_PRICE'):
        authorize(checked, details)


def test_emergency_close_keeps_the_quote_deadline_and_normal_close_keeps_the_writer_fence():
    now, details = scenario()
    emergency = build_close_authorization(details, now=now, group_id='synthetic-successor',
        command_id='synthetic-command', permit_id='synthetic-permit', quote_bound_handoff=True)
    assert emergency.command.expires_at == details.market_evidence.expires_at
    writer_expiry = utc_string(now + timedelta(seconds=8))
    details.session = details.session.model_copy(update={'lease_expires_at':writer_expiry})
    assert authorize(now, details).command.expires_at == writer_expiry


def test_explicit_zero_reprice_remains_exact_and_cannot_be_silently_changed():
    now,details=scenario()
    details.session=details.session.model_copy(update={'active_close_group_id':'synthetic-previous'})
    details.replacement_receipt=N(request=N(purpose='CLOSE_REPLACE',order_group_id='synthetic-previous'),
        previous_group=N(intent_id=details.active_close_intent_id,
                         legs=[N(leg_id=leg.leg_id, ratio_qty=abs(leg.ratio)) for leg in details.spec.legs]),
        orders=N(query=details.orders_evidence.query,
        lots=details.orders_evidence.lots, opening_fills=details.orders_evidence.opening_fills),
        remaining_groups=details.spec.groups,reprice_request=N(new_signed_limit='0'))
    with pytest.raises(OptionDomainError,match='ZERO_NET_PRICE_UNSUPPORTED'):authorize(now,details)
