"""Synthetic closed bars run through the actual shared engine, not JSON snapshots."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pydantic import ValidationError
import pytest
from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template, rule_idea_template_catalog
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine

PARAMS = dict(symbol='SPY', timeframe='5m', timezone='America/New_York', lookbackBars=1, threshold=0.0)
IDS = ['rule.close_change_momentum', 'rule.close_change_reversion']


def preview(key=IDS[0], **params):
    return preview_rule_idea_template(key, '1', PARAMS | params)


def synthetic_bars(closes):
    start = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    return [dict(timestamp=(start+timedelta(minutes=5*i)).isoformat(), open=c,
                 high=c+1, low=c-1, close=c, volume=100) for i, c in enumerate(closes)]


def replay(key, closes, **params):
    built = preview(key, **params)
    workflow = StrategyStudioWorkflowDefinition.model_validate(built['definition'])
    engine = StrategyStudioWorkflowEngine()
    assert not [issue for issue in engine.validate(workflow) if issue.severity == 'error']
    result = asyncio.run(engine.run(workflow, inputs={'bars': synthetic_bars(closes)}))
    assert result.status == 'completed', result.error
    return result.output['signals']


@pytest.mark.parametrize('key,closes,prices', [(IDS[0], [100.0]*50+[102.0,100.0], [102.0,100.0]),
                                             (IDS[1], [100.0]*50+[98.0,100.0], [98.0,100.0])])
def test_real_shared_engine_replays_entry_and_exit_exactly(key, closes, prices):
    signals = replay(key, closes)
    assert [s['action'] for s in signals] == ['BUY', 'EXIT_LONG']
    assert [s['barIndex'] for s in signals] == [50, 51]
    assert [s['price'] for s in signals] == prices
    assert [s['timestamp'] for s in signals] == [b['timestamp'] for b in synthetic_bars(closes)[-2:]]
    assert all(s['replaySource'] == 'signal_rule_engine_dsl_v3' for s in signals)


@pytest.mark.parametrize('key', IDS)
def test_fixed_lookback_and_threshold_have_real_semantics(key):
    assert replay(key, [100.0]*55) == []
    assert replay(key, [100.0]*50+[102.0,100.0], threshold=2.0) == []
    assert replay(key, [100.0]*50+[102.0,100.0,98.0,100.0], lookbackBars=2)


@pytest.mark.parametrize('key', IDS)
def test_generation_is_deterministic_and_returned_values_cannot_mutate_templates(key):
    one, two = preview(key), preview(key)
    assert one == two
    assert one['definitionHash'] != one['template']['templateHash']
    assert one['configurationHash'] is None and one['executionContractRequired']
    assert one['nativeJobsSubmitted'] == 0
    assert one['economicValidation'] == one['qualification'] == one['paperStreamingParity'] == 'NOT_ASSERTED'
    one['template']['entryOperator'] = 'unsafe'
    one['definition']['nodes'][0]['config']['symbol'] = 'BAD'
    assert preview(key) == two
    assert preview(key, threshold=1.0)['definitionHash'] != two['definitionHash']
    assert preview(key, threshold=1.0)['template']['templateHash'] == two['template']['templateHash']


@pytest.mark.parametrize('changed', [dict(symbol='spy'),dict(symbol=''),dict(timeframe='2m'),
    dict(timezone='Unknown/NotZone'),dict(lookbackBars=0),dict(lookbackBars=101),
    dict(lookbackBars=True),dict(lookbackBars='1'),dict(threshold=-1.0),dict(threshold=float('nan')),
    dict(threshold=float('inf')),dict(threshold='1.0'),dict(expression='untrusted()')])
def test_parameters_reject_invalid_boundaries_and_executable_fields(changed):
    with pytest.raises(ValidationError):
        preview(**changed)


@pytest.mark.parametrize('key,version', [('rule.structure_reference_exit','1'),(IDS[0],'2'),(IDS[0],'latest')])
def test_unsupported_mechanisms_and_versions_are_never_approximated(key, version):
    with pytest.raises(ValueError, match='Unsupported'):
        preview_rule_idea_template(key, version, PARAMS)


def test_catalog_is_summary_only_and_does_not_claim_other_families():
    result = rule_idea_template_catalog()
    assert [i['templateId'] for i in result['templates']][:2] == IDS
    assert len(result['templates']) == 11
    assert all('definition' not in i and 'parameterSchema' not in i for i in result['templates'])
    assert result['unsupportedFamilies'] == []
    assert any(t['templateId'] == 'rule.first_applied_entry_cycle' for t in result['templates'])
    old = deepcopy(result)
    result['templates'][0]['name'] = 'changed'
    assert rule_idea_template_catalog() == old
