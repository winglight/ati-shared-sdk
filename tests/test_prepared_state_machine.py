"""Frozen published v6 graph, unchanged Risk/EE; synthetic causal bars only."""
import asyncio
import copy
import json
from pathlib import Path

import pytest
from test_prepared_historical_replay import fixture, run
from ati_shared_sdk.common.historical_runtime import prepared
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, _extract_signal_rows
from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine


def actual_fixture():
    args = fixture()
    args['workflow'] = json.loads((Path(__file__).parent/'fixtures/prepared_second_pullback_workflow.json').read_text())
    args['instrument'].update(symbol='NVDA', assetClass='equity')
    price = 90
    for index, row in enumerate(args['warmup_bars'] + args['bars']):
        old = price
        price += [.7,.7,.7,.7,.7,-.15,.5,.7,-.15,.5,.7,.7][index % 12]
        row.update(symbol='NVDA', open=old, high=max(price,old)+.025,
                   low=min(price,old)-.025, close=price)
    return args


def workflow_result(args, rows):
    return asyncio.run(StrategyStudioWorkflowEngine().run(
        prepared._workflow(args['workflow']),
        inputs={'market_spy_5m': {'symbol':'NVDA','timeframe':'5m','bars':rows},
                'bars':rows, 'symbol':'NVDA','timeframe':'5m'},
        variables={'runtimeMode':'backtest','symbol':'NVDA','timeframe':'5m','timezone':'America/New_York'},
        trusted_internal_replay=True))


def test_actual_v6_runs_with_original_risk_and_ee_and_charges_fees():
    args = actual_fixture()
    original = copy.deepcopy(args)
    assert prepared.capability(args['workflow'], args['execution'])['available']
    result = run(args)
    assert result['roundCount'] == 5
    assert result['netPnl'] == pytest.approx(20.3)
    assert result['positionFlat']
    assert all(t['quantity'] == 1 for t in result['trades'])
    assert all(t['entryTime'] >= args['selected_at'] for t in result['trades'])
    charged = copy.deepcopy(args)
    charged['execution']['commissionPerContract'] = 2
    fees = run(charged)
    assert fees['roundCount'] == result['roundCount']
    assert fees['netPnl'] < result['netPnl']
    assert args == original


def test_actual_state_machine_prefix_and_serialized_checkpoint_match():
    args = actual_fixture()
    rows = args['warmup_bars'] + args['bars']
    full = workflow_result(args, rows)
    assert full.status == 'completed'
    signals = _extract_signal_rows(full.output)
    assert signals
    prefix = workflow_result(args, rows[:540])
    assert _extract_signal_rows(prefix.output) == [s for s in signals if s['timestamp'] <= rows[539]['timestamp']]
    features = next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id == 'trend_features')
    config = next(n['config'] for n in args['workflow']['nodes'] if n['type'] == 'feature.state_machine')
    canonical = scan_state_machine(features, config)
    checkpoint = None
    combined = []
    for start, end in [(0, 137), (137, 501), (501, len(features))]:
        part = scan_state_machine(features[start:end], config, checkpoints=checkpoint)
        combined.extend(part.feature_rows)
        checkpoint = json.loads(json.dumps(part.checkpoints))
    assert combined == canonical.feature_rows
    assert checkpoint == json.loads(json.dumps(canonical.checkpoints))


@pytest.mark.parametrize('kind', ['max_order_quantity', 'max_risk_per_trade', 'max_open_positions', 'max_symbol_position'])
def test_actual_risk_limits_remain_enforced(kind):
    args = actual_fixture()
    rule = next(r for r in args['workflow']['runtimeSpecs']['riskSpec']['rules'] if r['ruleType'] == kind)
    key = {'max_order_quantity':'maxQuantity', 'max_risk_per_trade':'maxRiskPerTrade',
           'max_open_positions':'maxOpenPositions','max_symbol_position':'maxSymbolPosition'}[kind]
    rule['params'][key] = .01
    result = run(args)
    assert result['roundCount'] == 0


def test_actual_missing_configured_stop_does_not_invent_distance():
    args = actual_fixture()
    for rule in args['workflow']['runtimeSpecs']['eeSpec']['rules']:
        if rule.get('semantic', '').startswith('hard_stop.'):
            rule['enabled'] = False
    assert run(args)['roundCount'] == 0


def test_actual_graph_keeps_state_across_session_boundary_from_fixed_origin():
    from datetime import datetime, timedelta
    args = actual_fixture()
    first_day = args['warmup_bars'] + args['bars']
    second_day = [{**row, 'timestamp': (datetime.fromisoformat(row['timestamp']) + timedelta(days=1)).isoformat()}
                  for row in args['bars']]
    all_rows = first_day + second_day
    full = workflow_result(args, all_rows)
    first = workflow_result(args, first_day)
    config = next(n['config'] for n in args['workflow']['nodes'] if n['type'] == 'feature.state_machine')
    features = next(n.output['data']['featureRows'] for n in full.node_runs if n.node_id == 'trend_features')
    before = scan_state_machine(features[:len(first_day)], config)
    continued = scan_state_machine(features[len(first_day):], config, checkpoints=json.loads(json.dumps(before.checkpoints)))
    canonical = scan_state_machine(features, config)
    assert continued.feature_rows == canonical.feature_rows[len(first_day):]
    assert continued.checkpoints == canonical.checkpoints
    full_signals = _extract_signal_rows(full.output)
    assert _extract_signal_rows(first.output) == [s for s in full_signals if s['timestamp'] <= first_day[-1]['timestamp']]
    assert [s for s in full_signals if s['timestamp'] >= second_day[0]['timestamp']]
    assert before.checkpoints['NVDA']['lastInputBarIndex'] == len(first_day) - 1
    assert continued.checkpoints['NVDA']['lastInputBarIndex'] == len(all_rows) - 1


def test_future_volatility_cannot_change_earlier_risk_inputs(monkeypatch):
    from ati_shared_sdk.common.historical_runtime import economics
    args = actual_fixture()
    observed = []
    original = economics.evaluate_runtime_risk_rule
    def traced(rule, **kwargs):
        result = original(rule, **kwargs)
        if rule.get('type') == 'max_risk_per_trade':
            observed.append((kwargs['signal']['timestamp'], kwargs['signal'].get('atr'), copy.deepcopy(result)))
        return result
    monkeypatch.setattr(economics, 'evaluate_runtime_risk_rule', traced)
    run(args)
    from datetime import datetime
    cutoff = datetime.fromisoformat(args['bars'][40]['timestamp'])
    before = [row for row in observed if row[0] < cutoff]
    observed.clear()
    changed = copy.deepcopy(args)
    for row in changed['bars'][40:]:
        row['high'] *= 2
    run(changed)
    assert before and before == [row for row in observed if row[0] < cutoff]
