"""Canonical token, fixed interval and lookback are separate contracts."""
import pytest
from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token, require_fixed_bar_timeframe_seconds
from ati_shared_sdk.common.market_data.timeframes import normalise_bar_timeframe
from ati_shared_sdk.common.workflow_runtime.workflow_engine import _interval_seconds, StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.schemas.strategy_spec import build_subscription_item_id, StrategySpecDocument, compute_strategy_spec_hash

@pytest.mark.parametrize('token,canonical,seconds', [('5 minutes','5m',300),('bar_5m','5m',300),('daily','1d',86400),('60min','60m',3600),('1w','1w',604800),('30s','30s',30)])
def test_fixed_interval_consumers_share_aliases(token,canonical,seconds):
    assert normalize_workflow_timeframe_token(token)==canonical
    assert _interval_seconds(token)==require_fixed_bar_timeframe_seconds(token)==seconds
    assert normalise_bar_timeframe(token)=='bar_'+canonical
    assert build_subscription_item_id('bars','SPY',token)=='SPY|bar_'+canonical

@pytest.mark.parametrize('token',['auto','chart','{{timeframe}}','300 bars','0m','-1m',''])
def test_unknown_intervals_never_fall_back_to_five_minutes(token):
    with pytest.raises(ValueError): _interval_seconds(token)

@pytest.mark.parametrize('token',['1M','1mo','monthly','BAR_1M'])
def test_calendar_month_is_never_a_minute_or_fixed_30_days(token):
    assert normalize_workflow_timeframe_token(token)=='1mo'
    assert normalise_bar_timeframe(token)=='bar_1mo'
    assert build_subscription_item_id('bars','SPY',token)=='SPY|bar_1mo'
    with pytest.raises(ValueError,match='calendar-aware'): _interval_seconds(token)

def test_zero_bar_rejected_by_market_data():
    with pytest.raises(ValueError): normalise_bar_timeframe('0m')

def test_lookback_bars_remains_a_duration_and_invalid_interval_is_reported():
    workflow=StrategyStudioWorkflowDefinition(workflowId='test',name='test',executionProfile={'symbol':'SPY','timeframe':'5m','duration':'300 bars'},nodes=[{'nodeId':'source','type':'source.market_bars','title':'Source','config':{'symbol':'SPY','timeframe':'300 bars'}}])
    assert workflow.execution_profile.duration=='300 bars'
    assert any(issue.code=='workflow_bar_timeframe_invalid' for issue in StrategyStudioWorkflowEngine().validate(workflow))

def test_new_primary_field_does_not_change_legacy_spec_hash_when_absent():
    old=StrategySpecDocument(metadata={'workflowId':'test','name':'test'})
    assert 'primaryTimeframe' not in old.model_dump(by_alias=True,exclude_none=True)
    payload=old.model_dump(by_alias=True,exclude_none=True)
    assert compute_strategy_spec_hash(old)==compute_strategy_spec_hash(StrategySpecDocument.model_validate(payload))
    explicit=old.model_copy(update={'primary_timeframe':'1h'})
    assert explicit.model_dump(by_alias=True)['primaryTimeframe']=='1h'
    assert compute_strategy_spec_hash(explicit)!=compute_strategy_spec_hash(old)

def test_source_envelope_does_not_invent_missing_interval():
    with pytest.raises(ValueError):
        StrategyStudioWorkflowEngine()._build_market_bars_output({'symbol':'SPY','bars':[]})

def test_source_envelope_canonicalizes_alias_for_downstream_consumers():
    output=StrategyStudioWorkflowEngine()._build_market_bars_output({'symbol':'SPY','timeframe':'5 minutes','bars':[]})
    assert output['data']['timeframe']=='5m'
