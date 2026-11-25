from copy import deepcopy
from datetime import datetime, timedelta, UTC
import pytest

from ati_shared_sdk.common.market_clock_context import (
    MARKET_CLOCK_FEATURES, project_market_clock_rows, validate_market_clock_config,
)
from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config, scan_state_machine

CLOCK = {'version': 'bar_clock.v1', 'timezone': 'America/New_York'}

def row(stamp='2026-10-21T13:30:00Z', **extra):
    return {'symbol': 'MNQ', 'timeframe': '5m', 'timestamp': stamp,
            'open': 100., 'high': 101., 'low': 99., 'close': 100., 'volume': 10., 'is_closed': True, **extra}

def config(**extra):
    return {'version': 'feature_state_machine.v1', 'partitionBy': ['symbol'],
            'orderBy': 'timestamp', 'evaluation': {'trigger': 'bar_close', 'transitionPolicy': 'first_match',
            'assignments': 'simultaneous', 'nullConditionPolicy': 'false'}, 'machines': [],
            'windows': {}, 'exports': {'day': 'marketLocalDate', 'weekday': 'marketLocalWeekday',
            'epoch': 'marketTimestampEpoch'}, 'marketClockContext': dict(CLOCK), **extra}

@pytest.mark.parametrize('stamp,date,start,end,weekday', [
    ('2026-03-08T06:55:00Z', '2026-03-08', '01:55:00', '03:00:00', 7),
    ('2026-11-01T05:55:00Z', '2026-11-01', '01:55:00', '01:00:00', 7),
    ('2026-10-22T03:55:00Z', '2026-10-21', '23:55:00', '00:00:00', 3),
    ('2026-10-21T13:30:00Z', '2026-10-21', '09:30:00', '09:35:00', 3),
])
def test_utc_duration_dst_and_local_start_date(stamp, date, start, end, weekday):
    source = row(stamp, availableAt='2026-11-01T08:00:00Z', revisionAvailableAt=None)
    projected = project_market_clock_rows([source], CLOCK)[0]
    assert projected['marketLocalDate'] == date
    assert projected['marketBarStartTime'] == start
    assert projected['marketBarCloseTime'] == end
    assert projected['marketLocalWeekday'] == weekday
    assert projected['marketBarEndEpoch'] - projected['marketTimestampEpoch'] == 300
    assert all(projected[k] == v for k, v in source.items())
    assert not any(k.startswith('execution') for k in projected)
    assert not (set(source) & MARKET_CLOCK_FEATURES)

def test_microseconds_not_truncated_and_inputs_not_mutated():
    source = row('2026-10-21T13:30:00.123456Z'); saved = deepcopy(source)
    projected = project_market_clock_rows([source], CLOCK)[0]
    assert projected['marketTimestampEpoch'] == datetime(2026,10,21,13,30,0,123456,tzinfo=UTC).timestamp()
    assert projected['marketTimestampEpoch'] != int(projected['marketTimestampEpoch'])
    assert source == saved

@pytest.mark.parametrize('extra', [
    {'timestamp': '2026-10-21T13:30:00'}, {'timeframe': '1M'}, {'timeframe': None},
    {'is_closed': False}, {'isClosed': False}, {'end': '2026-10-21T13:36:00Z'},
    {'start': '2026-10-21T13:29:00Z'}, {'timestampRole': 'end'},
    {'marketTimestampEpoch': True}, {'marketLocalDate': 'fake'}, {'marketBarEndEpoch': 0},
])
def test_bad_input_and_spoofed_fields_fail_closed(extra):
    with pytest.raises(ValueError): project_market_clock_rows([row(**extra)], CLOCK)

@pytest.mark.parametrize('bad', [None, {}, {'version':'bar_clock.v1','timezone':'UTC'},
    {'version':'bar_clock.v2','timezone':'America/New_York'}, {**CLOCK,'account':'fake'}])
def test_strict_config(bad):
    with pytest.raises(ValueError): validate_market_clock_config(bad)

@pytest.mark.parametrize('field', sorted(MARKET_CLOCK_FEATURES))
def test_reserved_outputs_and_undeclared_reads_rejected(field):
    with pytest.raises(ValueError): compile_state_machine_config(config(exports={field:'0'}))
    cfg=config(exports={'value':field});cfg.pop('marketClockContext')
    with pytest.raises(ValueError): compile_state_machine_config(cfg)
    # Upstream declaration does not authorize clock injection.
    with pytest.raises(ValueError): compile_state_machine_config(cfg, available_features={field})

def test_optin_features_and_hash_scoped_checkpoint():
    cfg=config(); program=compile_state_machine_config(cfg, available_features={'close'})
    first=scan_state_machine([row()], program)
    assert first.feature_rows[0]['day']=='2026-10-21'
    assert first.checkpoints['MNQ']['marketClockScope']=={'symbol':'MNQ','timeframe':'5m',**CLOCK}
    nextrow=row('2026-10-21T13:35:00Z')
    assert scan_state_machine([nextrow],program,checkpoints=first.checkpoints).feature_rows
    for bad in [row('2026-10-21T13:35:00Z',timeframe='1m')]:
        with pytest.raises(ValueError):scan_state_machine([bad],program,checkpoints=first.checkpoints)
    with pytest.raises(ValueError):scan_state_machine([row(),row('2026-10-21T13:35:00Z',timeframe='1m')],program)
    missing=deepcopy(first.checkpoints);missing['MNQ'].pop('marketClockScope')
    with pytest.raises(ValueError):scan_state_machine([nextrow],program,checkpoints=missing)

def test_dual_context_still_requires_real_provider():
    with pytest.raises(ValueError,match='execution_position_provider_unavailable'):
        scan_state_machine([row()],config(executionPositionContext='native_flat_pending.v1'))


def test_missing_closure_flag_not_inferred_from_timestamp_or_availability():
    source=row(end='2026-10-21T13:35:00Z',availableAt='2026-10-21T13:35:00Z')
    source.pop('is_closed')
    with pytest.raises(ValueError, match='market_clock_closed_bar_required'):
        project_market_clock_rows([source],CLOCK)


def test_explicit_null_and_global_store_shadow_rejected():
    with pytest.raises(ValueError, match='market_clock_context_invalid'):
        compile_state_machine_config(config(marketClockContext=None))
    with pytest.raises(ValueError, match='reserved'):
        compile_state_machine_config(config(stores={'marketBarEndEpoch':{'type':'level_set','maxItems':2}}))


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", ["source.market_bars", "input.market_bars"])
@pytest.mark.parametrize("completion", [
    {"isClosed": None},
    {"isClosed": None, "is_closed": True},
    {"closed": None},
    {"isClosed": False},
    {"is_closed": False},
    {"isClosed": True, "closed": False},
])
async def test_market_clock_consumes_historical_rows_across_optional_flag_boundary(source_type, completion):
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine

    workflow = StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "historical-clock", "name": "Historical clock",
        "nodes": [
            {"nodeId": "source", "type": source_type, "title": "Bars",
             "config": {"symbol": "MNQ", "timeframe": "5m"}},
            {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
            {"nodeId": "clock", "type": "feature.state_machine", "title": "Clock", "config": config()},
        ],
        "edges": [
            {"fromNodeId": "source", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$"},
            {"fromNodeId": "features", "toNodeId": "clock", "toInputKey": "features", "fromPath": "$"},
        ],
        "outputNodeId": "clock",
    })
    first = row("2026-08-31T23:55:00Z", end="2026-09-01T00:00:00Z")
    second = row("2026-09-01T00:00:00Z")
    second.pop("is_closed")
    second.update(completion, end=None, availableAt=None)
    bars = [first, second]
    saved = deepcopy(bars)
    run = await StrategyStudioWorkflowEngine().run(
        workflow, inputs={"source": {"bars": bars}}, variables={"runtimeMode": "backtest"},
        validate_workflow=False, emit_events=False,
    )
    assert bars == saved
    if False in completion.values():
        assert run.status == "failed"
        assert run.error == "market_clock_closed_bar_required"
    else:
        assert run.status == "completed", run.error
        assert [item["marketBarCloseTime"] for item in run.output["data"]["featureRows"]] == [
            "20:00:00", "20:05:00",
        ]
