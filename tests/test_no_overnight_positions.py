from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.risk_runtime import (
    SUPPORTED_RUNTIME_RISK_RULE_SCOPES,
    evaluate_runtime_risk_rule,
    historical_no_overnight_positions_exit,
    no_overnight_positions_state,
)
from ati_shared_sdk.common.session_risk import (
    SessionCalendar,
    SessionPolicyError,
    historical_session_liquidation,
    no_overnight_rule_params,
    normalize_no_overnight_params,
    session_entry_time,
)
from ati_shared_sdk.common.risk_ee_spec import (
    build_strategy_risk_overlay_v3_json_schema,
    get_strategy_risk_rule_registry,
)
from ati_shared_sdk.common.spec_layering import StrategyRiskOverlayV3
from ati_shared_sdk.common.strategy_v3_runtime import (
    compile_strategy_v3_risk,
    normalize_persisted_strategy_v3_risk_overlay,
)


def _window(opened='2026-07-06T09:30:00-04:00', closed='2026-07-06T16:00:00-04:00', **extra):
    return {'sessionOpen': opened, 'sessionClose': closed, 'startTime': opened[:10] + 'T00:00:00Z', **extra}


def _rule(**extra):
    return {'ruleId': 'day-flat', 'type': 'no_overnight_positions', 'params': {}, **extra}


def _overlay(**extra):
    return {'schemaVersion': 'strategy-risk-overlay.v3', 'rules': [{
        'ruleId': 'day-flat', 'ruleType': 'no_overnight_positions', 'subjectScope': 'position_group',
        'phase': 'continuous', 'action': 'block', 'hardConstraint': True,
        'params': {'noEntryBeforeCloseMinutes': 5, 'forceCloseBeforeCloseMinutes': 1}, **extra,
    }]}


def _evaluate(at, *, scope='preEntry', context=None, **rule):
    return evaluate_runtime_risk_rule(_rule(**rule), scope=scope,
        signal={'timestamp': at, 'symbol': 'MNQ'},
        runtime_context={'sessionWindows': [_window()], **(context or {})})


def test_rule_is_optional_and_disabled_rows_and_spec_are_noops():
    assert no_overnight_rule_params(None) is None
    assert no_overnight_rule_params({'rules': {}}) is None
    assert no_overnight_rule_params(_overlay(enabled=False)) is None
    assert no_overnight_rule_params({'enabled': False, 'rules': {'position': [_rule()]}}) is None
    assert _evaluate('not-a-timestamp', enabled=False) is None
    compiled = compile_strategy_v3_risk(_overlay(enabled=False, params={'oldFormValue': 'draft'}))
    assert compiled['rules']['position'][0]['enabled'] is False
    assert no_overnight_rule_params(compiled) is None
    normalized = normalize_persisted_strategy_v3_risk_overlay(_overlay(enabled=False, params={'oldFormValue': 'draft'}))
    assert normalized['rules'][0]['params'] == {'oldFormValue': 'draft'}


def test_registry_schema_and_v3_compilation_use_independent_risk_contract():
    assert SUPPORTED_RUNTIME_RISK_RULE_SCOPES['no_overnight_positions'] == {'preEntry', 'position'}
    assert get_strategy_risk_rule_registry()['no_overnight_positions']['params'] == {'noEntryBeforeCloseMinutes': 5, 'forceCloseBeforeCloseMinutes': 1}
    schema = build_strategy_risk_overlay_v3_json_schema()['properties']['rules']['items']
    assert 'no_overnight_positions' in schema['properties']['ruleType']['enum']
    assert schema['properties']['enabled']['default'] is True
    compiled = compile_strategy_v3_risk(_overlay())
    assert compiled['rules']['position'][0]['type'] == 'no_overnight_positions'
    assert no_overnight_rule_params(compiled) == {'noEntryBeforeCloseMinutes': 5, 'forceCloseBeforeCloseMinutes': 1}
    assert no_overnight_rule_params(StrategyRiskOverlayV3.model_validate(_overlay())) is not None
    assert all(not rules for group, rules in compiled['rules'].items() if group != 'position')


@pytest.mark.parametrize('params', [
    {'noEntryBeforeCloseMinutes': -1}, {'forceCloseBeforeCloseMinutes': float('inf')},
    {'noEntryBeforeCloseMinutes': float('nan')}, {'noEntryBeforeCloseMinutes': True},
    {'noEntryBeforeCloseMinutes': 0, 'forceCloseBeforeCloseMinutes': 1},
    {'timezone': 'America/New_York'}, {'enabled': False},
])
def test_invalid_params_fail_closed_and_are_rejected_at_compile(params):
    with pytest.raises(ValueError):
        normalize_no_overnight_params(params)
    with pytest.raises((ValueError, ValidationError)):
        compile_strategy_v3_risk(_overlay(params=params))
    result = _evaluate('2026-07-06T18:00:00Z', params=params)
    assert result['decision'] == 'block'
    assert result['reasonCode'] == 'SESSION_PARAMS_INVALID'


@pytest.mark.parametrize('extra', [{'subjectScope': 'strategy_portfolio'}, {'phase': 'pre_trade'}, {'action': 'allow'}, {'hardConstraint': False}])
def test_wrong_v3_binding_or_relaxation_is_rejected(extra):
    with pytest.raises(ValueError):
        compile_strategy_v3_risk(_overlay(**extra))


def test_stricter_duplicate_rule_is_never_relaxed():
    spec = {'rules': {'position': [
        _rule(params={'noEntryBeforeCloseMinutes': 20, 'forceCloseBeforeCloseMinutes': 10}),
        _rule(params={'noEntryBeforeCloseMinutes': 1, 'forceCloseBeforeCloseMinutes': 0}),
        _rule(enabled=False, params={'noEntryBeforeCloseMinutes': 40, 'forceCloseBeforeCloseMinutes': 20}),
    ]}}
    assert no_overnight_rule_params(spec) == {'noEntryBeforeCloseMinutes': 20, 'forceCloseBeforeCloseMinutes': 10}


@pytest.mark.parametrize(('at', 'decision'), [('2026-07-06T19:54:59Z', 'allow'), ('2026-07-06T19:55:00Z', 'block'), ('2026-07-06T20:00:00Z', 'block')])
def test_entry_cutoff_is_inclusive_and_session_close_is_exclusive(at, decision):
    assert _evaluate(at)['decision'] == decision
    result = _evaluate(at, scope='position', context={'hasOpenPosition': False})
    assert result['decision'] == decision
    assert result['action'] is None


def test_open_position_cutoff_and_original_session_survive_new_session_restart():
    entered = '2026-07-06T14:00:00Z'
    assert _evaluate('2026-07-06T19:58:59Z', scope='position', context={'positionEntry': entered})['decision'] == 'allow'
    due = _evaluate('2026-07-06T19:59:00Z', scope='position', context={'positionEntry': entered})
    assert due['action'] == 'flatten'
    assert due['reasonCode'] == 'SESSION_LIQUIDATION_DUE'
    windows = [_window(), _window('2026-07-07T09:30:00-04:00', '2026-07-07T16:00:00-04:00')]
    result = _evaluate('2026-07-07T14:00:00Z', scope='position', context={'positionEntry': entered, 'sessionWindows': windows})
    assert result['action'] == 'flatten'
    assert result['metrics']['sessionClose'] == '2026-07-06T20:00:00+00:00'


def test_unknown_position_entry_never_claims_position_is_safe():
    result = _evaluate('2026-07-06T14:00:00Z', scope='position')
    assert result['decision'] == 'block'
    assert result['action'] == 'flatten'
    assert result['reasonCode'] == 'POSITION_SESSION_MISSING'


@pytest.mark.parametrize('rows', [None, [], [{'sessionOpen': '2026-07-06T09:30:00', 'sessionClose': '2026-07-06T16:00:00'}], [_window(), _window()]])
def test_missing_invalid_calendar_fails_closed_and_observable(rows):
    result = _evaluate('2026-07-06T14:00:00Z', context={'sessionWindows': rows})
    assert result['decision'] == 'block'
    assert result['metrics']['evaluated'] is False
    assert result['reasonCode'].startswith('SESSION_CALENDAR_')
    with pytest.raises(SessionPolicyError):
        historical_session_liquidation(rows, {'timestamp': '2026-07-06T19:59:00Z', 'open': 1}, '1m', '2026-07-06T14:00:00Z')


def test_naive_signal_timestamp_is_rejected_instead_of_assuming_utc():
    assert _evaluate('2026-07-06T14:00:00')['reasonCode'] == 'SESSION_TIMESTAMP_INVALID'


def test_dst_offsets_and_early_close_are_owned_by_explicit_calendar():
    winter = [_window('2026-03-06T09:30:00-05:00', '2026-03-06T16:00:00-05:00')]
    summer = [_window('2026-03-09T09:30:00-04:00', '2026-03-09T16:00:00-04:00')]
    assert no_overnight_positions_state('2026-03-06T20:54:00Z', {}, session_windows=winter)['entryBlocked'] is False
    assert no_overnight_positions_state('2026-03-09T19:55:00Z', {}, session_windows=summer)['entryBlocked'] is True
    early = [_window('2026-11-27T09:30:00-05:00', '2026-11-27T13:00:00-05:00')]
    state = no_overnight_positions_state('2026-11-27T17:59:00Z', {}, session_windows=early)
    assert state['forceCloseDue'] is True
    assert state['metrics']['sessionClose'] == '2026-11-27T18:00:00+00:00'


def test_eth_calendar_does_not_become_rth_only_and_holiday_has_no_inferred_session():
    eth = [_window('2026-07-05T18:00:00-04:00', '2026-07-06T17:00:00-04:00')]
    assert no_overnight_positions_state('2026-07-06T02:00:00Z', {}, session_windows=eth)['entryBlocked'] is False
    holiday = no_overnight_positions_state('2026-07-03T15:00:00Z', {}, session_windows=eth)
    assert holiday['entryBlocked'] is True
    assert holiday['reasonCode'] == 'OUTSIDE_EXCHANGE_SESSION'


def test_calendar_filters_symbol_and_never_borrows_other_symbols_hours():
    rows = [_window(symbol='MNQ'), _window('2026-07-06T09:30:00-04:00', '2026-07-06T13:00:00-04:00', symbol='XYZ')]
    assert no_overnight_positions_state('2026-07-06T18:00:00Z', {}, session_windows=rows, symbol='mnq')['entryBlocked'] is False
    assert no_overnight_positions_state('2026-07-06T18:00:00Z', {}, session_windows=rows, symbol='XYZ')['entryBlocked'] is True
    assert no_overnight_positions_state('2026-07-06T18:00:00Z', {}, session_windows=rows, symbol='OTHER')['reasonCode'] == 'SESSION_CALENDAR_MISSING'
    assert no_overnight_positions_state('2026-07-06T18:00:00Z', {}, session_windows=rows)['reasonCode'] == 'SESSION_SYMBOL_REQUIRED'


def test_daily_entry_labels_and_close_fills_are_session_aware():
    rows = [_window()]
    assert session_entry_time(rows, '2026-07-06T00:00:00Z', '1d') == datetime(2026, 7, 6, 13, 30, tzinfo=timezone.utc)
    assert session_entry_time(rows, '2026-07-06T00:00:00Z', '1d', at_close=True) is None
    assert session_entry_time(rows, '2026-07-06T19:54:00Z', '1m', at_close=True, no_entry_before_close_minutes=5) is None


def test_historical_legacy_exact_close_uses_close_price_only_at_close():
    result = historical_session_liquidation([_window()], {'timestamp': '2026-07-06T19:59:00Z', 'open': 100, 'close': 105}, '1m', '2026-07-06T14:00:00Z')
    assert result['timestamp'] == datetime(2026, 7, 6, 20, tzinfo=timezone.utc)
    assert result['price'] == 105
    assert result['priceSource'] == 'close'


def test_new_risk_historical_cutoff_defaults_one_minute_and_never_uses_future_close():
    bar = {'timestamp': '2026-07-06T19:58:00Z', 'open': 100, 'close': 999}
    result = historical_no_overnight_positions_exit(bar, '5m', {}, session_windows=[_window()], position_entry='2026-07-06T14:00:00Z')
    assert result['timestamp'] == datetime(2026, 7, 6, 19, 58, tzinfo=timezone.utc)
    assert result['price'] == 100
    assert result['forceCloseCutoff'] == datetime(2026, 7, 6, 19, 59, tzinfo=timezone.utc)
    assert result['priceSource'] == 'open'
    exact = historical_no_overnight_positions_exit(bar, '1m', {}, session_windows=[_window()], position_entry='2026-07-06T14:00:00Z')
    assert exact['price'] == 999
    assert exact['timestamp'] == datetime(2026, 7, 6, 19, 59, tzinfo=timezone.utc)


@pytest.mark.parametrize('at', ['2026-07-06T20:00:00Z', '2026-07-07T13:30:00Z'])
def test_historical_gap_and_next_session_never_fake_timely_liquidation(at):
    rows = [_window(), _window('2026-07-07T09:30:00-04:00', '2026-07-07T16:00:00-04:00')]
    with pytest.raises(SessionPolicyError) as exc:
        historical_no_overnight_positions_exit({'timestamp': at, 'open': 100, 'close': 999}, '1m', {}, session_windows=rows, position_entry='2026-07-06T14:00:00Z')
    assert exc.value.code == 'SESSION_LIQUIDATION_MISSED'


@pytest.mark.parametrize('bar', [
    {'timestamp': '2026-07-06T19:58:00Z', 'open': float('nan')},
    {'timestamp': '2026-07-06T19:58:00Z', 'open': 0},
    {'timestamp': '2026-07-06T19:58:00Z', 'close': 100},
])
def test_historical_missing_price_fails_instead_of_silent_carry(bar):
    with pytest.raises(SessionPolicyError) as exc:
        historical_no_overnight_positions_exit(bar, '5m', {}, session_windows=[_window()], position_entry='2026-07-06T14:00:00Z')
    assert exc.value.code == 'SESSION_LIQUIDATION_PRICE_UNAVAILABLE'


def test_historical_straddling_open_before_actual_entry_is_rejected():
    with pytest.raises(SessionPolicyError) as exc:
        historical_no_overnight_positions_exit({'timestamp': '2026-07-06T19:58:00Z', 'open': 100}, '5m', {}, session_windows=[_window()], position_entry='2026-07-06T19:58:30Z')
    assert exc.value.code == 'SESSION_LIQUIDATION_PRICE_UNAVAILABLE'


def test_calendar_can_be_cached_and_explicit_execution_alias_is_used():
    cached = SessionCalendar([_window()])
    assert session_entry_time(cached, '2026-07-06T14:00:00Z', '1m') is not None
    result = evaluate_runtime_risk_rule(_rule(), scope='preEntry', signal={'timestamp': '2026-07-06T14:00:00Z', 'symbol': 'MNQ'}, runtime_context={'execution': {'noOvernightSessionWindows': [_window()]}})
    assert result['decision'] == 'allow'


def test_absent_constraint_does_not_change_default_templates():
    from ati_shared_sdk.common.risk_ee_spec import build_minimal_risk_management_spec
    from ati_shared_sdk.common.workflow_generation import strategy_v3_workflow_runtime_defaults
    assert no_overnight_rule_params(build_minimal_risk_management_spec()) is None
    assert no_overnight_rule_params(strategy_v3_workflow_runtime_defaults()['runtimeSpecs']['riskSpec']) is None


def test_extreme_finite_offset_is_observably_blocked_without_overflow():
    result = _evaluate('2026-07-06T14:00:00Z', params={'noEntryBeforeCloseMinutes': 1e300})
    assert result['decision'] == 'block'
    assert result['reasonCode'] == 'SESSION_PARAMS_INVALID'


def test_future_position_entry_cannot_produce_a_safe_position_decision():
    result = _evaluate('2026-07-06T14:00:00Z', scope='position', context={'positionEntry': '2026-07-06T15:00:00Z'})
    assert result['action'] == 'flatten'
    assert result['reasonCode'] == 'POSITION_TIMESTAMP_INVALID'


def test_signal_cannot_supply_calendar_evidence_in_place_of_runtime_adapter():
    result = evaluate_runtime_risk_rule(_rule(), scope='preEntry', signal={
        'timestamp': '2026-07-06T14:00:00Z', 'symbol': 'MNQ',
        'sessionWindows': [_window()],
    })
    assert result['decision'] == 'block'
    assert result['reasonCode'] == 'SESSION_CALENDAR_MISSING'


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_long_and_short_entries_share_the_same_calendar_cutoff(side):
    result = evaluate_runtime_risk_rule(_rule(), scope='preEntry', signal={
        'timestamp': '2026-07-06T19:55:00Z', 'symbol': 'MNQ', 'side': side,
    }, runtime_context={'sessionWindows': [_window()]})
    assert result['decision'] == 'block'


def test_omitted_enabled_preserves_existing_v3_serialized_shape():
    raw = _overlay()
    parsed = StrategyRiskOverlayV3.model_validate(raw)
    assert parsed.rules[0].enabled is True
    assert 'enabled' not in parsed.model_dump(by_alias=True)['rules'][0]
    disabled = StrategyRiskOverlayV3.model_validate(_overlay(enabled=False))
    assert disabled.model_dump(by_alias=True)['rules'][0]['enabled'] is False


def test_prompt_json_schema_accepts_only_supported_no_overnight_contract():
    from jsonschema import validate, ValidationError as SchemaValidationError
    schema = build_strategy_risk_overlay_v3_json_schema()
    validate(_overlay(), schema)
    validate(_overlay(enabled=False), schema)
    for payload in [_overlay(action='allow'), _overlay(hardConstraint=False), _overlay(params={'noEntryBeforeCloseMinutes': -1, 'forceCloseBeforeCloseMinutes': 0})]:
        with pytest.raises(SchemaValidationError):
            validate(payload, schema)


@pytest.mark.parametrize('params', [[], False, '5,1'])
def test_malformed_runtime_params_cannot_fall_back_to_allowed_defaults(params):
    result = _evaluate('2026-07-06T14:00:00Z', params=params)
    assert result['decision'] == 'block'
    assert result['reasonCode'] == 'SESSION_PARAMS_INVALID'
    with pytest.raises(SessionPolicyError):
        no_overnight_rule_params({'rules': {'position': [_rule(params=params)]}})


@pytest.mark.parametrize('group', ['preEntry', 'position'])
def test_legacy_risk_semantic_validation_accepts_both_runtime_phases(group):
    from types import SimpleNamespace
    from ati_shared_sdk.common.risk_ee_spec import _validate_risk_spec
    from ati_shared_sdk.common.schemas.strategy_spec import RiskManagementSpec
    def validate(rule):
        issues = []
        spec = SimpleNamespace(spec_layering_mode='legacy_v2', risk_management_spec=RiskManagementSpec(
            schemaVersion='risk.v2', riskSpecId='risk-test', rules={group: [rule]},
        ))
        _validate_risk_spec(spec, issues)
        return issues
    assert validate(_rule()) == []
    assert validate(_rule(enabled=False, params={'draft': True})) == []
    assert any('must be >=' in issue.message for issue in validate(_rule(params={'noEntryBeforeCloseMinutes': 0})))
    assert any('must be an object' in issue.message for issue in validate(_rule(params=[])))
