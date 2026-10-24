from copy import deepcopy
import asyncio
from datetime import datetime,UTC
import pytest
from ati_shared_sdk.common.rule_idea_templates import preview_rule_idea_template
from ati_shared_sdk.common.strategy_semantics import compile_signal_rule_engine_config
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def definition():
    return preview_rule_idea_template('rule.market_clock','1',dict(symbol='MES',timeframe='5m',timezone='America/New_York',entryTime='01:55:00',exitTime='02:55:00'))['definition']


def result(d):
    rows=[dict(symbol='MES',timeframe='5m',timestamp=datetime(2025,9,3,6,55,tzinfo=UTC),open=100.,high=101.,low=99.,close=100.,volume=1.)]
    r=asyncio.run(StrategyStudioWorkflowEngine().run(StrategyStudioWorkflowDefinition.model_validate(d),inputs={'bars':rows}))
    assert r.status=='completed',r.error
    return r.output['signals'][0]


def test_exit_metadata_opt_in_is_separate_from_entry_template_and_old_output_unchanged():
    d=definition();cfg=next(n['config'] for n in d['nodes'] if n['nodeId']=='signal')
    assert 'metadata' not in result(d)
    cfg['signalTemplate']={'metadata':{'entryOnly':{'type':'constant','value':'entry'}}}
    assert 'metadata' not in result(d)
    cfg['exitSignalTemplate']={'metadata':{'nextBarOpenContract':{'type':'constant','value':'exact_next_open.v1'},
        'expectedNextBarOpenEpoch':{'type':'constant','value':1756882800.}}}
    sig=result(d)
    assert sig['action']=='EXIT_LONG'
    assert sig['metadata']=={'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':1756882800.}


@pytest.mark.parametrize('bad',[{'entryPrice':{'type':'constant','value':1.}}, {'metadata':{'clock':{'type':'feature','ref':'inventedClock'}}},'arbitrary'])
def test_exit_template_rejects_nonmetadata_or_unknown_operands(bad):
    cfg=next(n['config'] for n in definition()['nodes'] if n['nodeId']=='signal')
    cfg['exitSignalTemplate']=bad
    with pytest.raises(ValueError):compile_signal_rule_engine_config(cfg,available_features={'entryClock','exitClock'})
