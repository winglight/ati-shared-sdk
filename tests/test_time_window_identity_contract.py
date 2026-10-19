"""Regression for a validated Silver Bullet UTC window silently compiling away."""
from copy import deepcopy
import re

import pytest

from ati_shared_sdk.common.risk_ee_spec import (
    normalize_time_window_gate_params, build_strategy_risk_overlay_v3_json_schema,
)
from ati_shared_sdk.common.risk_runtime import evaluate_time_window_gate_rule
from ati_shared_sdk.common.spec_layering import StrategyRiskOverlayV3
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk


def params(window_id='custom.silver.ny'):
    # Exact incident window, including inclusive minute thresholds.
    return {'timezone': 'America/New_York', 'sessions': [], 'windows': [{
        'windowId': window_id, 'label': 'Silver Bullet NY signal window',
        'startUtcStandard': '15:00', 'endUtcStandard': '15:59',
        'startUtcDaylight': '14:00', 'endUtcDaylight': '14:59'}]}


def overlay(value=None, enabled=True):
    return {'schemaVersion': 'strategy-risk-overlay.v3', 'rules': [{
        'ruleId': 'ny_signal_window', 'ruleType': 'time_window_gate',
        'subjectScope': 'strategy_portfolio', 'phase': 'pre_trade',
        'enabled': enabled, 'hardConstraint': True, 'action': 'block',
        'params': value if value is not None else params()}]}


@pytest.mark.parametrize('window_id', ['silver.ny', 'CUSTOM.silver.ny', '', 'custom.', 'ETH', 'ETH.3'])
@pytest.mark.parametrize('boundary', ['normalizer', 'strict_save', 'compile'])
def test_unknown_canonical_window_identity_is_rejected_at_every_boundary(window_id, boundary):
    value = params(window_id)
    before = deepcopy(value)
    with pytest.raises(ValueError, match='windowId.*unsupported'):
        if boundary == 'normalizer': normalize_time_window_gate_params(value)
        elif boundary == 'strict_save':
            StrategyRiskOverlayV3.model_validate(overlay(value), context={'strict_risk_contract': True})
        else: compile_strategy_v3_risk(overlay(value))
    assert value == before


@pytest.mark.parametrize('timestamp,expected', [
    ('2022-02-01T14:59:00Z', 'block'), ('2022-02-01T15:00:00Z', 'allow'),
    ('2022-02-01T15:59:00Z', 'allow'), ('2022-02-01T16:00:00Z', 'block'),
    ('2022-06-01T13:59:00Z', 'block'), ('2022-06-01T14:00:00Z', 'allow'),
    ('2022-06-01T14:59:00Z', 'allow'), ('2022-06-01T15:00:00Z', 'block'),
])
def test_valid_incident_custom_window_keeps_exact_winter_summer_decisions(timestamp, expected):
    value = params()
    compiled = compile_strategy_v3_risk(overlay(value))['rules']['preEntry'][0]['params']
    assert compiled == value
    assert normalize_time_window_gate_params(compiled) == compiled
    result = evaluate_time_window_gate_rule(rule_id='test', rule_type='time_window_gate', scope='preEntry',
        signal={'timestamp': timestamp, 'symbol': 'MES'}, params=compiled)
    assert result['decision'] == expected


@pytest.mark.parametrize('sessions,ids', [(['RTH'], ['RTH']), (['ETH'], ['ETH.1', 'ETH.2']),
                                        (['RTH', 'ETH'], ['RTH', 'ETH.1', 'ETH.2'])])
def test_named_session_generation_and_round_trip_remain_unchanged(sessions, ids):
    value = {'timezone': 'America/New_York', 'sessions': sessions}
    compiled = normalize_time_window_gate_params(value)
    assert [w['windowId'] for w in compiled['windows']] == ids
    assert normalize_time_window_gate_params(compiled) == compiled
    assert compile_strategy_v3_risk(overlay(compiled))['rules']['preEntry'][0]['params'] == compiled


@pytest.mark.parametrize('source', ['legacy', 'custom'])
def test_local_editor_clocks_with_generated_custom_identity_remain_supported(source):
    value = {'timezone': 'America/New_York', 'sessions': []}
    value['windows' if source == 'legacy' else 'customWindows'] = [{'start': '10:00', 'end': '10:59'}]
    result = normalize_time_window_gate_params(value)
    assert result['windows'][0]['windowId'] == 'custom.1'
    assert result['windows'][0]['startUtcStandard'] == '15:00'
    assert result['windows'][0]['startUtcDaylight'] == '14:00'
    assert normalize_time_window_gate_params(result) == result


@pytest.mark.parametrize('source', ['legacy', 'custom'])
def test_explicit_unknown_local_identity_cannot_generate_unreloadable_utc_window(source):
    value = {'timezone': 'America/New_York', 'sessions': []}
    value['windows' if source == 'legacy' else 'customWindows'] = [{'windowId': 'silver.ny', 'start': '10:00', 'end': '10:59'}]
    with pytest.raises(ValueError, match='custom.<stable-id>'):
        normalize_time_window_gate_params(value)


def test_explicit_custom_editor_removal_still_removes_existing_custom_windows():
    value = params()
    value.update(sessions=['RTH'], customWindows=[])
    assert [w['windowId'] for w in normalize_time_window_gate_params(value)['windows']] == ['RTH']


def test_empty_compiled_gate_fails_strict_boundary_instead_of_certifying_block_all():
    value = {'timezone': 'America/New_York', 'sessions': [], 'windows': []}
    with pytest.raises(ValueError, match='compiled UTC trading window'):
        StrategyRiskOverlayV3.model_validate(overlay(value), context={'strict_risk_contract': True})


def test_disabled_rule_and_read_only_legacy_preview_are_preserved_without_execution():
    value = overlay(params('silver.ny'), enabled=False)
    assert compile_strategy_v3_risk(value)['rules']['preEntry'][0]['params'] == params('silver.ny')
    assert StrategyRiskOverlayV3.model_validate(overlay(params('silver.ny'))).rules[0].params == params('silver.ny')


def test_published_window_schema_describes_same_supported_identity_contract():
    schema = build_strategy_risk_overlay_v3_json_schema()
    def find(value):
        if isinstance(value, dict):
            if 'windowId' in value.get('properties', {}): return value['properties']['windowId']
            for child in value.values():
                found = find(child)
                if found: return found
        elif isinstance(value, list):
            for child in value:
                found = find(child)
                if found: return found
    rule = find(schema)
    assert re.fullmatch(rule['pattern'], 'custom.silver.ny')
    assert re.fullmatch(rule['pattern'], 'ETH.1')
    assert not re.fullmatch(rule['pattern'], 'silver.ny')


def test_named_window_deselected_by_empty_sessions_is_rejected_not_relabelled_custom():
    value = params('RTH')
    before = deepcopy(value)
    assert normalize_time_window_gate_params(value)['windows'] == []
    with pytest.raises(ValueError, match='compiled UTC trading window'):
        compile_strategy_v3_risk(overlay(value))
    assert value == before
