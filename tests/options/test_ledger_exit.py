from copy import deepcopy
from decimal import Decimal

import pytest

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exit_evaluator import ExitState, evaluate_exit, tighten_stop
from ati_shared_sdk.common.options.ledger import project_cashflows
from ati_shared_sdk.common.options.models import FeeRevision, Fill, OptionExitPolicy


def project(golden, fills=None, fees=None):
    return project_cashflows([Fill.model_validate(f) for f in (golden["fills"] if fills is None else fills)],
        [FeeRevision.model_validate(f) for f in (golden["fees"] if fees is None else fees)],
        group_actions={g["order_group_id"]: g["action"] for g in golden["order_groups"]})


def test_spy_actual_cash_and_contract_count(golden):
    result = project(golden)
    assert (result.entry_cashflow, result.exit_cashflow, result.fees_cash, result.net_cashflow) == (Decimal(-260), Decimal(340), Decimal("5.2"), Decimal("74.8"))
    assert result.total_traded_contracts == 8 and result.fill_count == 4
    assert set(result.quantities.values()) == {0} and result.fees_final
    from ati_shared_sdk.common.options.contract import content_hash
    from ati_shared_sdk.common.options.models import IngestExecutionSample, OptionSelection
    from ati_shared_sdk.common.options.research_exchange import sample_projection
    sample = {**golden["sample"], "environment": "PAPER"}
    sample["content_hash"] = content_hash("OptionExecutionSample", sample)
    details = deepcopy(golden["sample_details"])
    details["sample_ref"]["content_hash"] = sample["content_hash"]
    for fill in details["actual_fills"]:
        fill["source"] = "ALPACA"
    assert sample_projection(IngestExecutionSample.model_validate(dict(sample=sample, details=details)),
        OptionSelection.model_validate(golden["selection"])) == result


def test_expiration_cash_uses_native_retirement_without_inventing_a_closing_fill_or_time(golden):
    from types import SimpleNamespace as N
    from ati_shared_sdk.common.options.canonical import digest
    from ati_shared_sdk.common.options.models import OptionExecutionSpec
    from ati_shared_sdk.common.options.round_cashflows import RoundLifecycleEffect, project_round_cashflows
    spec = OptionExecutionSpec.model_validate(golden['plan']['spec'])
    opening = [Fill.model_validate(fill) for fill in golden['fills'][:2]]
    effects = []
    for fill in opening:
        activity = 'expiry-' + fill.leg_id
        effects.append(RoundLifecycleEffect(context=spec.execution_target, source='IB_ACCOUNT', activity_id=activity,
            event_ref=digest(['IB_ACCOUNT', activity, 1]), revision=1, kind='EXPIRATION', effective_at=None,
            effective_date='2026-10-09', attributions=[dict(lot_id='lot-' + fill.leg_id, basket_id=spec.basket_id,
                round_id='expiry-round', leg_id=fill.leg_id, contract_id=fill.contract_id,
                signed_option_contracts_delta=-fill.contracts if fill.side=='BUY' else fill.contracts,
                delivered_shares=0, cash_delta='0')]))
    evidence = N(fills=opening, fee_revisions=[FeeRevision.model_validate(fee) for fee in golden['fees'][:2]],
        lifecycle_effects=effects, delivery_lots=[], delivery_exits=[], protection=N(
            groups=[N(order_group=N(order_group_id=g['order_group_id'], action=g['action'])) for g in golden['order_groups']],
            lots=[N(contract_id=fill.contract_id, signed_remaining_contracts=0) for fill in opening]))
    result = project_round_cashflows(evidence)
    assert result.quantities_agree and not any(result.quantities.values()) and result.delivery_flat
    assert result.entry_cashflow == -260 and result.exit_cashflow == 0 and result.net_cashflow == Decimal('-262.6')
    assert result.fill_count == 2 and result.total_traded_contracts == 4
    assert result.closing_at is None and result.closing_ny_date == '2026-10-09'
    evidence.fee_revisions = []
    unknown = project_round_cashflows(evidence)
    assert unknown.fees_cash is None and unknown.net_cashflow is None and not unknown.fees_final


def test_duplicate_execution_and_late_fee_revision_do_not_add_rounds_or_contracts(golden):
    fills = golden["fills"] * 3
    fees = golden["fees"] * 2
    correction = {**golden["fees"][0], "revision": 2, "fee_cash": "1.7"}
    result = project(golden, fills=fills, fees=[correction, *fees, correction])
    assert result.total_traded_contracts == 8 and result.fill_count == 4
    assert result.fees_cash == Decimal("5.6") and result.net_cashflow == Decimal("74.4")


def test_missing_fees_are_unknown_and_rebates_are_signed(golden):
    missing = project(golden, fees=[])
    assert missing.fees_cash is None and missing.net_cashflow is None and not missing.fees_final
    assert len(missing.missing_fee_fill_ids) == 4
    fees = deepcopy(golden["fees"])
    fees[0]["fee_cash"] = "-1.3"
    fees[1]["status"] = "PROVISIONAL"
    result = project(golden, fees=fees)
    assert result.fees_cash == Decimal("2.6") and not result.fees_final


def test_bust_removes_the_leg_fact_without_fabricating_a_close(golden):
    bust = {**golden["fills"][0], "revision": 2, "is_bust": True}
    result = project(golden, fills=[bust, *golden["fills"]])
    assert result.total_traded_contracts == 6 and result.fill_count == 3
    assert result.quantities[bust["contract_id"]] == -2


@pytest.mark.parametrize("change,reason", [("price", "CONTENT_HASH_CONFLICT"), ("owner", "FILL_IDENTITY_CONFLICT"), ("fee", "CONTENT_HASH_CONFLICT")])
def test_financial_identity_conflicts_are_not_silently_overwritten(golden, change, reason):
    fills, fees = deepcopy(golden["fills"]), deepcopy(golden["fees"])
    if change == "fee":
        fees.append({**fees[0], "fee_cash": "9"})
    else:
        fills.append({**fills[0], **({"price": "9"} if change == "price" else {"order_group_id": "other"})})
    with pytest.raises(OptionDomainError, match=reason):
        project(golden, fills=fills, fees=fees)


def test_qqq_credit_cash_and_fee_vector(golden):
    # Same four actual leg executions, transformed to the QQQ credit walkthrough.
    fills = deepcopy(golden["fills"])
    for f, side, price in zip(fills, ["SELL", "BUY", "BUY", "SELL"], ["2.5", "1.3", "1.4", "0.8"]):
        f.update(side=side, price=price, contracts=1)
    fees = [{**fee, "fee_cash": "0.65"} for fee in golden["fees"]]
    result = project(golden, fills=fills, fees=fees)
    assert (result.entry_cashflow, result.exit_cashflow, result.fees_cash, result.net_cashflow) == (120, -60, Decimal("2.6"), Decimal("57.4"))


def policy(golden, **overrides):
    return OptionExitPolicy.model_validate({**golden["plan"]["spec"]["exit_policy"], **overrides})


def evaluate(p, state, value, **kwargs):
    return evaluate_exit(p, state, now=utc_datetime("2026-10-05T14:10:00Z"),
                         liquidation_value=value, actual_entry_signed_premium="-1.2", **kwargs)


def test_credit_signed_value_stop_and_take_profit(golden):
    p = policy(golden, initial_stop_value="-1.8", take_profit_value="-0.6")
    state = ExitState(Decimal("-1.8"))
    assert evaluate(p, state, "-1.9").reason == "STOP"
    assert evaluate(p, state, "-0.6").reason == "TAKE_PROFIT"
    assert evaluate(p, state, "-1.1").action == "HOLD"
    assert tighten_stop(state, "-1.5").effective_stop == Decimal("-1.5")
    with pytest.raises(OptionDomainError, match="STOP_LOOSENING_FORBIDDEN"):
        tighten_stop(state, "-2")


def test_trailing_activation_highwater_and_stop_never_fall(golden):
    p = policy(golden, initial_stop_value="-1.8", take_profit_value=None,
               trailing_enabled=True, trailing_activation_profit="0.3", trailing_distance="0.2")
    state = ExitState(Decimal("-1.8"))
    before = evaluate(p, state, "-1.1")
    assert not before.state.trailing_active
    active = evaluate(p, before.state, "-0.8")
    assert active.state.trailing_active and active.state.effective_stop == Decimal("-1")
    higher = evaluate(p, active.state, "-0.6")
    assert higher.state.effective_stop == Decimal("-0.8")
    stop = evaluate(p, higher.state, "-0.9")
    assert stop.reason == "STOP" and stop.state.effective_stop == Decimal("-0.8")


def test_time_and_emergency_exit_do_not_depend_on_quote(golden):
    p = policy(golden)
    state = ExitState(Decimal("1"))
    missing = evaluate(p, state, None)
    assert missing.action == "RECONCILE" and missing.reason == "MARKET_DATA_UNAVAILABLE"
    due = evaluate_exit(p, state, now=utc_datetime(p.due_at), liquidation_value=None,
                        actual_entry_signed_premium=None)
    assert due.action == "CLOSE" and due.reason == "DUE_AT"
    emergency = evaluate_exit(p, state, now=utc_datetime(p.due_at), liquidation_value="0.5",
                              actual_entry_signed_premium=None, emergency_reason="ASSIGNMENT_REVIEW",
                              residual_exposure=True)
    assert emergency.action == "REDUCE_RESIDUAL" and emergency.reason == "ASSIGNMENT_REVIEW"


def test_residuals_never_use_whole_group_trailing(golden):
    result = evaluate(policy(golden), ExitState(Decimal("1")), "2", residual_exposure=True)
    assert result.action == "RECONCILE" and result.reason == "RESIDUAL_EXPOSURE"


def test_lifecycle_research_v2_recomputes_cash_and_keeps_date_only_closure(golden):
    from ati_shared_sdk.common.options.canonical import digest, decimal_string
    from ati_shared_sdk.common.options.contract import content_hash
    from ati_shared_sdk.common.options.models import IngestExecutionSample, OptionSelection
    from ati_shared_sdk.common.options.research_exchange import sample_projection
    fills = deepcopy(golden['fills'][:2])
    for fill in fills:
        fill['source'] = 'ALPACA'
    long, short = fills
    effects = [dict(source='ALPACA_ACTIVITIES', activity_id=digest('exercise'), revision=1, kind='EXERCISE',
        effective_at=None, effective_date='2026-10-09', attributions=[dict(opening_fill_id=long['fill_id'],
            leg_id=long['leg_id'], contract_id=long['contract_id'], signed_option_contracts_delta=-2,
            delivered_shares=200, cash_delta='-120000')]),
        dict(source='ALPACA_ACTIVITIES', activity_id=digest('expiry'), revision=1, kind='EXPIRATION',
        effective_at=None, effective_date='2026-10-09', attributions=[dict(opening_fill_id=short['fill_id'],
            leg_id=short['leg_id'], contract_id=short['contract_id'], signed_option_contracts_delta=2,
            delivered_shares=0, cash_delta='0')])]
    stock = dict(fill_id='stock-1', broker_execution_id='native-stock-1', quantity=200, price='601',
        effective_at='2026-10-09T20:00:00Z', fee_cash='0.123456789012', fee_status='PROVISIONAL')
    sample = dict(golden['sample'], schema='option.execution-sample/v2', environment='PAPER', closed_at=None,
        closed_ny_date='2026-10-09', option_exit_cashflow='0', lifecycle_cashflow='-120000', delivery_exit_cashflow='120200',
        exit_cashflow='200', fees_cash='2.723456789012', net_pnl='-62.723456789012', fees_status='PROVISIONAL',
        stock_fill_count=1, closed_stock_shares=200)
    sample['content_hash'] = content_hash('OptionExecutionSampleV2', sample)
    details = dict(sample_ref={key:sample[key] for key in ('instance_id','source_event_id','revision','content_hash')},
        actual_fills=fills, fee_revisions=deepcopy(golden['fees'][:2]), interventions=[], lifecycle_effects=effects,
        delivery_exits=[dict(exit_id=digest('exit'), source='ALPACA_ACTIVITIES', activity_id=effects[0]['activity_id'],
            opening_fill_id=long['fill_id'], side='SELL', executions=[stock])], delivery_reserved_shares=0, pending_delivery_exit=False)
    event = IngestExecutionSample.model_validate(dict(sample=sample, details=details))
    result = sample_projection(event, OptionSelection.model_validate(golden['selection']))
    assert result.net_cashflow == Decimal('-62.723456789012') and result.delivery_flat
    assert result.closing_at is None and result.closing_ny_date == '2026-10-09'
    assert result.fill_count == 2 and result.stock_fill_count == 1 and not any(result.quantities.values())
    forged = event.model_dump(mode='json', by_alias=True)
    forged['details']['delivery_exits'][0]['executions'][0]['price'] = '602'
    with pytest.raises(OptionDomainError, match='CASHFLOW_MISMATCH'):
        sample_projection(IngestExecutionSample.model_validate(forged), OptionSelection.model_validate(golden['selection']))
