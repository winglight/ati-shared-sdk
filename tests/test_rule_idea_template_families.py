"""Real shared-engine causal replay; synthetic fixtures never submit market jobs."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json

from pydantic import ValidationError
import pytest

from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template, rule_idea_template_catalog
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine

SOURCE = dict(symbol='SPY', timeframe='5m', timezone='America/New_York')
CASES = {
    'rule.market_clock': SOURCE | dict(entryTime='09:30:00', exitTime='09:40:00'),
    'rule.session_vwap': SOURCE | dict(resetTime='09:30:00', priceSource='close', threshold=0.),
    'rule.closed_higher_timeframe': SOURCE | dict(lookbackBars=1, threshold=0., contextTimeframe='15m', contextLookbackBars=1, contextThreshold=0.),
    'rule.first_trigger_cycle': SOURCE | dict(lookbackBars=1, threshold=0.),
    'rule.close_change_fixed_exit': SOURCE | dict(lookbackBars=1, threshold=0., stopPoints=2., takeProfitRR=2.),
    'rule.close_change_prior_low_exit': SOURCE | dict(lookbackBars=1, threshold=0., structureLookbackBars=5, tickSize=.01, stopOffsetTicks=1, maxRiskPerTrade=1000., takeProfitRR=2.),
    'rule.close_change_atr_exit': SOURCE | dict(lookbackBars=1, threshold=0., atrPeriod=14, atrMultiple=1.5, takeProfitRR=2.),
}


def bars(closes, *, start=datetime(2024, 1, 2, 14, 30, tzinfo=UTC), minutes=5):
    return [dict(symbol='SPY', timeframe=f'{minutes}m', timestamp=(start+timedelta(minutes=minutes*i)).isoformat(),
                 open=c, high=c+1, low=c-1, close=c, volume=100, is_closed=True) for i, c in enumerate(closes)]


def run(key, rows, *, context=None, **changes):
    built = preview_rule_idea_template(key, '1', CASES[key] | changes)
    definition = StrategyStudioWorkflowDefinition.model_validate(built['definition'])
    inputs = {'bars': {'symbol': 'SPY', 'timeframe': '5m', 'bars': rows}}
    if context is not None:
        inputs['contextBars'] = {'symbol': 'SPY', 'timeframe': '15m', 'bars': context}
    result = asyncio.run(StrategyStudioWorkflowEngine().run(definition, inputs=inputs))
    assert result.status == 'completed', result.error
    return result


def events(result):
    return [(s['barIndex'], s['action'], s['price']) for s in result.output['signals']]


def feature_rows(result, node_id='features'):
    return next(n.output['data']['featureRows'] for n in result.node_runs if n.node_id == node_id)


@pytest.mark.parametrize('key', CASES)
def test_all_new_families_are_deterministic_compiled_previews_and_never_claim_a_native_run(key):
    one = preview_rule_idea_template(key, '1', CASES[key])
    expected = deepcopy(one)
    assert one['technicalValidation'] == 'SHARED_SCHEMA_AND_COMPILER'
    assert one['nativeJobsSubmitted'] == 0 and one['configurationHash'] is None
    assert one['executionContractRequired']
    assert one['economicValidation'] == one['qualification'] == one['paperStreamingParity'] == 'NOT_ASSERTED'
    one['template']['name'] = 'caller mutation'
    one['definition']['nodes'][0]['config']['symbol'] = 'BAD'
    assert preview_rule_idea_template(key, '1', CASES[key]) == expected
    changed = preview_rule_idea_template(key, '1', CASES[key] | {'symbol': 'QQQ'})
    assert changed['template']['templateHash'] == expected['template']['templateHash']
    assert changed['definitionHash'] != expected['definitionHash']


@pytest.mark.parametrize('date,hour', [('2024-03-08', 14), ('2024-03-11', 13), ('2024-11-01', 13), ('2024-11-04', 14)])
def test_clock_uses_actual_new_york_dst_bar_label_with_exact_entry_and_exit(date, hour):
    rows = bars([100., 102., 101., 103.], start=datetime.fromisoformat(f'{date}T{hour}:30:00+00:00'))
    result = run('rule.market_clock', rows)
    assert events(result) == [(0, 'BUY', 100.), (2, 'EXIT_LONG', 101.)]
    assert [s['timestamp'] for s in result.output['signals']] == [rows[i]['timestamp'] for i in [0, 2]]
    assert all(s['replaySource'] == 'signal_rule_engine_dsl_v3' for s in result.output['signals'])


def test_clock_does_not_invent_missing_bars_half_day_close_or_a_catchup_event():
    # A half day fixture has no 16:00 bar, therefore no close-clock event.
    rows = bars([100., 101., 102.])
    result = run('rule.market_clock', rows, exitTime='16:00:00')
    assert events(result) == [(0, 'BUY', 100.)]
    assert run('rule.market_clock', rows[1:]).output['signals'][0]['action'] == 'EXIT_LONG'


def test_vwap_volume_weight_reset_and_zero_volume_come_from_the_real_session_kernel():
    rows = bars([100., 104., 98., 105.])
    rows[1]['volume'] = 300
    result = run('rule.session_vwap', rows)
    assert events(result) == [(1, 'BUY', 104.), (2, 'EXIT_LONG', 98.), (3, 'BUY', 105.)]
    assert [r['sessionVwap'] for r in feature_rows(result)] == pytest.approx([100, 103, 102, 102.5])
    tomorrow = bars([200., 202.], start=datetime(2024, 1, 3, 14, 30, tzinfo=UTC))
    reset = run('rule.session_vwap', rows + tomorrow)
    assert [r['sessionVwap'] for r in feature_rows(reset)[-2:]] == [200, 201]
    zero = [{**r, 'volume': 0} for r in rows]
    assert run('rule.session_vwap', zero).output['signals'] == []


def test_vwap_prefix_is_causal_and_future_prices_do_not_rewrite_prior_events():
    rows = bars([100., 104., 98., 105., 1000., 1.])
    full = run('rule.session_vwap', rows)
    prefix = run('rule.session_vwap', rows[:4])
    assert feature_rows(prefix) == feature_rows(full)[:4]
    assert prefix.output['signals'] == [s for s in full.output['signals'] if s['barIndex'] < 4]


def test_closed_higher_context_never_uses_a_future_unclosed_bar():
    rows = bars([100., 102., 104., 106., 108., 110., 100., 102.])
    context = bars([100., 102., 104.], minutes=15)
    result = run('rule.closed_higher_timeframe', rows, context=context)
    assert events(result) == [(5, 'BUY', 110.), (6, 'EXIT_LONG', 100.), (7, 'BUY', 102.)]
    joined = feature_rows(result, 'closedContext')
    assert [r['ctx_15m__contextChange'] for r in joined] == [None]*5 + [2., 2., 2.]
    context[-1].update(high=1_000_001., low=999_999., open=1_000_000., close=1_000_000.)
    changed = run('rule.closed_higher_timeframe', rows, context=context)
    assert events(changed) == events(result)
    assert feature_rows(changed, 'closedContext') == joined
    assert run('rule.closed_higher_timeframe', rows[:5], context=context[:1]).output['signals'] == []


def test_first_trigger_cycle_ignores_repeats_and_rearms_only_after_exit():
    rows = bars([100., 102., 104., 106., 100., 102., 104.])
    result = run('rule.first_trigger_cycle', rows)
    assert events(result) == [(1, 'BUY', 102.), (4, 'EXIT_LONG', 100.), (5, 'BUY', 102.)]
    cycle = feature_rows(result, 'cycle')
    assert [r['firstEntry'] for r in cycle] == [False, True, False, False, False, True, False]
    assert [r['cycleExit'] for r in cycle] == [False, False, False, False, True, False, False]
    assert run('rule.first_trigger_cycle', rows[:4]).output['signals'] == result.output['signals'][:1]


def test_first_trigger_has_fixed_canonical_origin_and_serializable_checkpoint_continuation():
    from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine
    rows = bars([100., 102., 104., 106., 100., 102., 104.])
    result = run('rule.first_trigger_cycle', rows)
    cfg = next(n['config'] for n in preview_rule_idea_template('rule.first_trigger_cycle', '1', CASES['rule.first_trigger_cycle'])['definition']['nodes'] if n['nodeId'] == 'cycle')
    inputs = feature_rows(result)
    canonical = scan_state_machine(inputs, cfg)
    left = scan_state_machine(inputs[:3], cfg)
    checkpoint = json.loads(json.dumps(left.checkpoints))
    right = scan_state_machine(inputs[3:], cfg, checkpoints=checkpoint)
    assert left.feature_rows + right.feature_rows == canonical.feature_rows
    assert right.checkpoints == canonical.checkpoints


@pytest.mark.parametrize('key,changes', [
    ('rule.market_clock', {'timezone': 'UTC'}), ('rule.market_clock', {'entryTime': '24:00:00'}),
    ('rule.market_clock', {'entryTime': '09:40:00'}), ('rule.market_clock', {'timeframe': '1d'}),
    ('rule.session_vwap', {'resetTime': '9:30'}), ('rule.session_vwap', {'priceSource': 'arbitrary'}),
    ('rule.session_vwap', {'threshold': float('nan')}), ('rule.session_vwap', {'script': 'exec()'}),
    ('rule.closed_higher_timeframe', {'contextTimeframe': '5m'}),
    ('rule.closed_higher_timeframe', {'contextLookbackBars': True}),
    ('rule.close_change_fixed_exit', {'stopPoints': 0.}),
    ('rule.close_change_fixed_exit', {'takeProfitRR': float('inf')}),
    ('rule.close_change_prior_low_exit', {'structureLookbackBars': 0}),
    ('rule.close_change_prior_low_exit', {'tickSize': 0.}),
    ('rule.close_change_prior_low_exit', {'stopOffsetTicks': True}),
    ('rule.close_change_atr_exit', {'atrPeriod': '14'}), ('rule.close_change_atr_exit', {'atrMultiple': -1.}),
])
def test_new_family_parameters_fail_closed_without_arbitrary_scripts_or_approximation(key, changes):
    with pytest.raises(ValidationError):
        preview_rule_idea_template(key, '1', CASES[key] | changes)


@pytest.mark.parametrize('key', ['rule.close_change_fixed_exit', 'rule.close_change_atr_exit', 'rule.close_change_prior_low_exit'])
def test_exit_templates_use_original_shared_economics_stop_target_fills_and_fees(key):
    from test_prepared_historical_replay import fixture, run as economic_run
    args = fixture()
    args['workflow'] = preview_rule_idea_template(key, '1', CASES[key] | {'symbol': 'QQQ'})['definition']
    args['warmup_bars'] = args['warmup_bars'][-50:]
    # Nonzero rising momentum crosses the fixed target. ATR target is made
    # reachable using its explicit parameter, without changing its shared EE.
    if key.endswith('atr_exit'):
        args['workflow'] = preview_rule_idea_template(key, '1', CASES[key] | {'symbol': 'QQQ', 'atrMultiple': .5})['definition']
    for i, row in enumerate(args['bars']):
        row.update(open=101+i*.2, close=101.2+i*.2, high=102+i*.2, low=100+i*.2)
    original = deepcopy(args)
    result = economic_run(args)
    assert args == original
    assert result['roundCount'] > 0 and result['positionFlat']
    assert any(t['exitReason'] == 'take_profit' for t in result['trades'])
    assert all(t['commission'] > 0 and t['initialStopRisk']['initialRiskPoints'] > 0 for t in result['trades'])
    assert all(t['entryTime'] >= args['selected_at'].replace('+00:00', 'Z') for t in result['trades'])
    assert result['trades'][0]['entryTime'] == '2026-01-05T14:35:00Z'
    assert result['trades'][0]['entryPrice'] == 101.2  # shared next-bar-open fill
    if key.endswith('fixed_exit'):
        assert result['trades'][0]['initialStopRisk']['initialRiskPoints'] == 2.
        assert result['trades'][0]['exitPrice'] == 105.2
    blocked = deepcopy(args)
    blocked['workflow']['runtimeSpecs']['riskSpec']['rules'] = [{
        'ruleId': 'max-order', 'ruleType': 'max_order_quantity', 'subjectScope': 'order_intent',
        'phase': 'pre_trade', 'action': 'block', 'hardConstraint': True, 'params': {'maxQuantity': .01}}]
    assert economic_run(blocked)['roundCount'] == 0
    charged = deepcopy(args)
    charged['execution']['commissionPerContract'] = 3.
    charged_result = economic_run(charged)
    assert charged_result['roundCount'] == result['roundCount']
    assert charged_result['netPnl'] < result['netPnl']


@pytest.mark.parametrize('failure', ['missing', 'wrong_timeframe', 'wrong_symbol', 'wrong_row', 'open_row', 'raw_list', 'late_available', 'late_revision', 'unknown_available'])
def test_explicit_context_source_binding_fails_closed_instead_of_generic_bars_fallback(failure):
    built = preview_rule_idea_template('rule.closed_higher_timeframe', '1', CASES['rule.closed_higher_timeframe'])
    rows = bars([100., 102., 104., 106., 108., 110., 100.])
    context = {'symbol': 'SPY', 'timeframe': '15m', 'bars': bars([100., 102.], minutes=15)}
    inputs = {'bars': {'symbol': 'SPY', 'timeframe': '5m', 'bars': rows}, 'contextBars': context}
    if failure == 'missing':
        del inputs['contextBars']
    elif failure == 'wrong_timeframe':
        context['timeframe'] = '5m'
    elif failure == 'wrong_symbol':
        context['symbol'] = 'QQQ'
    elif failure == 'wrong_row':
        context['bars'][0]['timeframe'] = '5m'
    elif failure == 'open_row':
        context['bars'][0]['is_closed'] = False
    elif failure == 'raw_list':
        inputs['contextBars'] = context['bars']
    elif failure == 'late_available':
        context['bars'][1]['availableAt'] = '2024-01-02T16:00:00Z'
    elif failure == 'late_revision':
        context['bars'][1]['revisionAvailableAt'] = '2024-01-02T16:00:00Z'
    else:
        context['bars'][1]['availableAt'] = None
    result = asyncio.run(StrategyStudioWorkflowEngine().run(
        StrategyStudioWorkflowDefinition.model_validate(built['definition']), inputs=inputs))
    assert result.status == 'failed'
    assert 'explicit_market_bars_' in str(result.error)
    assert not (result.output or {}).get('signals')


def test_context_catalog_and_actual_prepared_adapter_agree_about_native_limit():
    from ati_shared_sdk.common.historical_runtime.prepared import capability
    from test_prepared_historical_replay import fixture
    summary = next(t for t in rule_idea_template_catalog()['templates'] if t['templateId'] == 'rule.closed_higher_timeframe')
    assert summary['status'] == 'PREVIEW_ONLY_EXPLICIT_SOURCES'
    assert summary['nativeExecutionSupported'] is False
    assert summary['runtimeAdapterSupport'] == 'EXPLICIT_SOURCE_ENVELOPES_REQUIRED'
    assert summary['preparedHistoricalReplay'] == 'UNSUPPORTED_MULTI_TIMEFRAME'
    assert summary['requiredInputBindings'] == ['bars', 'contextBars']
    built = preview_rule_idea_template(summary['templateId'], '1', CASES[summary['templateId']])
    assert built['nativeExecutionSupported'] is False
    assert built['template']['preparedHistoricalReplay'] == summary['preparedHistoricalReplay']
    actual = capability(built['definition'], fixture()['execution'])
    assert not actual['available'] and 'unsupported' in actual['reason']


def test_existing_ordinary_source_keeps_generic_bar_inputs_without_new_opt_in():
    params = SOURCE | dict(lookbackBars=1, threshold=0.)
    built = preview_rule_idea_template('rule.close_change_momentum', '1', params)
    rows = bars([100., 102., 100.])
    result = asyncio.run(StrategyStudioWorkflowEngine().run(
        StrategyStudioWorkflowDefinition.model_validate(built['definition']), inputs={'bars': rows}))
    assert result.status == 'completed', result.error
    assert events(result) == [(1, 'BUY', 102.), (2, 'EXIT_LONG', 100.)]


@pytest.mark.parametrize('key', CASES)
def test_new_template_versions_are_immutable_and_do_not_resolve_latest(key):
    with pytest.raises(ValueError, match='Unsupported'):
        preview_rule_idea_template(key, 'latest', CASES[key])


def test_original_close_change_hashes_remain_stable_after_additive_family_registration():
    expected = {
        'rule.close_change_momentum': ('b3650e59911070b3656f97a16dbb33aa8efea4907b31abb63069dd4e763e0063',
            'ad3f48fc9b46a08163cdb5f88b78aba799e050f5b5bd07401bc2f389e26d3777'),
        'rule.close_change_reversion': ('26f6a650e5f02638d2fb1cc755ab74f9c0fff2190ecb4620d7749f00f6314b1a',
            'b59a3abd77d9ffe9ed7a00c2bd635ea6e88eca4f3d46351c9336fa67c11113bb'),
    }
    for key, (definition_hash, template_hash) in expected.items():
        preview = preview_rule_idea_template(key, '1', SOURCE | {'lookbackBars': 1, 'threshold': 0.})
        assert preview['definitionHash'] == definition_hash
        assert preview['template']['templateHash'] == template_hash


def test_prior_low_structure_reference_is_causal_and_is_actually_materialized_into_signal():
    rows = bars([100., 100., 100., 100., 100., 102., 104.])
    rows[5]['low'] = 90.  # current bar is excluded from the declared prior window
    result = run('rule.close_change_prior_low_exit', rows)
    signals = result.output['signals']
    assert signals and signals[0]['referenceLevels']['structureExtreme'] == 99.
    assert signals[-1]['referenceLevels']['structureExtreme'] == 90.
    prefix = run('rule.close_change_prior_low_exit', rows[:6])
    assert prefix.output['signals'] == signals[:1]


def test_prior_low_exit_does_not_invent_reference_when_signal_binding_is_missing():
    from test_prepared_historical_replay import fixture, run as economic_run
    args = fixture()
    args['warmup_bars'] = args['warmup_bars'][-50:]
    args['workflow'] = preview_rule_idea_template('rule.close_change_prior_low_exit', '1',
        CASES['rule.close_change_prior_low_exit'] | {'symbol': 'QQQ'})['definition']
    for i, row in enumerate(args['bars']):
        row.update(open=101+i*.2, close=101.2+i*.2, high=102+i*.2, low=100+i*.2)
    next(n for n in args['workflow']['nodes'] if n['nodeId'] == 'signal')['config'].pop('signalTemplate')
    assert economic_run(args)['roundCount'] == 0
