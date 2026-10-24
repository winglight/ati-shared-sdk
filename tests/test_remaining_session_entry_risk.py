from datetime import UTC, datetime, timedelta
from dataclasses import asdict

import pytest

from ati_shared_sdk.common.pretrade_risk import ExecutionAccountRiskSnapshot
from ati_shared_sdk.common.prop_evaluation import AccountRuleState
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule

STAMP = datetime(2025, 10, 1, 15, tzinfo=UTC)


def account():
    a = AccountRuleState(risk_spec={'rules': {'account': [{'type': 'period_loss_limit',
        'params': {'window': 'trading_session', 'amount': 200}}]}}, initial_balance=10_000)
    a.advance(timestamp=STAMP, equity=10_000, balance=10_000)
    return a


def evaluate(owner, *, quantity=1, point_value=2, stop=80, symbol='MNQ', timestamp=STAMP, mode=True):
    rule = {'ruleId': 'original.daily.remaining', 'type': 'max_risk_per_trade',
        'params': {'maxRiskPerTrade': 200, 'stopDistancePoints': stop}}
    if mode:
        rule['params']['riskBudgetScope'] = 'remaining_session_after_fees'
    return evaluate_runtime_risk_rule(rule, scope='order',
        signal={'action': 'BUY', 'symbol': symbol, 'timestamp': timestamp, 'quantity': quantity},
        point_value_resolver=lambda _: point_value,
        runtime_context={'executionAccountRiskSnapshot': owner})


@pytest.mark.parametrize('cash,fee,expected', [(10000, 1.24, 'allow'), (9950, 1.24, 'block'),
    (9960, 0, 'allow'), (9960, 1.24, 'block'), (10100, 1.24, 'allow'), (9800, 1.24, 'block')])
def test_actual_remaining_budget_includes_losses_and_both_fill_fees(cash, fee, expected):
    owner = ExecutionAccountRiskSnapshot.from_owner(account(), symbol='MNQ', timestamp=STAMP,
        cash=cash, round_trip_commission=fee)
    result = evaluate(owner)
    assert result['decision'] == expected
    assert result['metrics']['estimatedRisk'] == 160
    assert result['metrics']['roundTripCommission'] == fee
    assert result['metrics']['remainingSessionBudget'] == 200 + cash - 10000


def test_mes_four_contracts_use_total_fee_and_original_stop_distance():
    owner = ExecutionAccountRiskSnapshot.from_owner(account(), symbol='MES', timestamp=STAMP,
        cash=9964, round_trip_commission=4.96)
    result = evaluate(owner, quantity=4, point_value=5, stop=8, symbol='MES')
    assert result['decision'] == 'block'
    assert result['metrics']['estimatedRisk'] == 160
    assert result['metrics']['maxRiskPerTrade'] == pytest.approx(159.04)


@pytest.mark.parametrize('kind', ['missing', 'serialized', 'wrong_symbol', 'wrong_clock'])
def test_strategy_fields_and_wrong_owner_scope_cannot_supply_account_evidence(kind):
    owner = ExecutionAccountRiskSnapshot.from_owner(account(), symbol='MNQ', timestamp=STAMP,
        cash=10000, round_trip_commission=1.24)
    if kind == 'missing': owner = None
    elif kind == 'serialized': owner = asdict(owner)
    result = evaluate(owner, symbol='MES' if kind == 'wrong_symbol' else 'MNQ',
        timestamp=STAMP + timedelta(minutes=5) if kind == 'wrong_clock' else STAMP)
    assert result['decision'] == 'block'
    assert result['metrics']['ownerAvailable'] is False


def test_existing_scalar_risk_without_opt_in_preserves_its_contract():
    result = evaluate(None, mode=False)
    assert result['decision'] == 'allow'
    assert result['metrics']['maxRiskPerTrade'] == 200
    assert 'roundTripCommission' not in result['metrics']


def test_real_account_session_reset_reopens_only_the_new_session_budget():
    a = account()
    a.advance(timestamp=STAMP, equity=9950, balance=9950)
    old = ExecutionAccountRiskSnapshot.from_owner(a, symbol='MNQ', timestamp=STAMP,
        cash=9950, round_trip_commission=1.24)
    assert evaluate(old)['decision'] == 'block'
    stamp = STAMP + timedelta(days=1)
    a.advance(timestamp=stamp, equity=9950, balance=9950)
    new = ExecutionAccountRiskSnapshot.from_owner(a, symbol='MNQ', timestamp=stamp,
        cash=9950, round_trip_commission=1.24)
    assert evaluate(new, timestamp=stamp)['decision'] == 'allow'
