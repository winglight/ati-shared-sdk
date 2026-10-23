"""Versioned, allow-listed rule ideas compiled by the shared workflow engine.

These build finite-history signal definitions. Native data/economic admission,
Risk/EE, fills, fees and research qualification remain the existing owners.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from .workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine

TEMPLATE_SCHEMA = 'ati.rule-idea-template.v1'
BUILDER_VERSION = 'close-change-builder.1'


class CloseChangeParameters(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    symbol: str = Field(pattern=r'^[A-Z0-9][A-Z0-9._/-]{0,31}$')
    timeframe: Literal['1m', '5m', '15m', '30m', '1h', '1d']
    timezone: str = Field(min_length=1, max_length=64)
    lookbackBars: int = Field(ge=1, le=100)
    threshold: float = Field(ge=0, le=1_000_000_000)

    @field_validator('timezone')
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError('timezone must name an installed IANA timezone') from None
        return value


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


_TEMPLATES = {
    'rule.close_change_momentum': {'name': 'Single-period close-change momentum',
        'hypothesis': 'A positive fixed-lookback absolute close change persists; exit on a negative change.',
        'entryOperator': 'gt', 'exitOperator': 'lt', 'entryThresholdSign': 1, 'exitThresholdSign': -1},
    'rule.close_change_reversion': {'name': 'Single-period close-change reversion',
        'hypothesis': 'A negative fixed-lookback absolute close change reverts; exit on a positive change.',
        'entryOperator': 'lt', 'exitOperator': 'gt', 'entryThresholdSign': -1, 'exitThresholdSign': 1},
}


def _template(template_id: str, version: str):
    if version != '1' or template_id not in _TEMPLATES:
        raise ValueError('Unsupported immutable rule idea template/version')
    item = deepcopy(_TEMPLATES[template_id])
    item.update(schemaVersion=TEMPLATE_SCHEMA, templateId=template_id, version='1',
                builderVersion=BUILDER_VERSION, direction='long_only', thresholdUnit='PRICE',
                expression='close - close[-lookbackBars]', unknownPolicy='no_signal',
                requiredNodes=['source.market_bars', 'feature.indicator_pack',
                               'decision.signal_rule_engine', 'execution.trade_signal_batch'],
                runtimeModel='HISTORICAL_BAR_END', semanticVerification='SHARED_ENGINE_SIGNAL_REPLAY',
                parameterSchema=CloseChangeParameters.model_json_schema(),
                configurationHashIncludes='Native admission must additionally bind source/window/economics/Risk/EE/fill')
    item['templateHash'] = _hash(item)
    return item


def rule_idea_template_catalog() -> dict[str, Any]:
    """Small immutable summary catalog; no generated definitions or histories."""
    items = []
    for key in _TEMPLATES:
        item = _template(key, '1')
        items.append({name: item[name] for name in ('templateId', 'version', 'name', 'templateHash', 'runtimeModel')}
                     | {'status': 'SUPPORTED', 'track': 'RULE'})
    return {'schemaVersion': TEMPLATE_SCHEMA, 'templates': items,
            'unsupportedFamilies': ['CLOCK_EVENT', 'SESSION_VWAP', 'CLOSED_HIGHER_TIMEFRAME',
                                    'FIRST_TRIGGER_SINGLE_POSITION', 'FIXED_STRUCTURE_ATR_EXIT'],
            'economicValidation': 'NOT_ASSERTED', 'qualification': 'NOT_ASSERTED',
            'paperStreamingParity': 'NOT_ASSERTED'}


def preview_rule_idea_template(template_id: str, version: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Validate, build and compile one definition. Does not run or save it."""
    item = _template(template_id, version)
    params = CloseChangeParameters.model_validate(parameters).model_dump(mode='json')
    binding_hash = _hash({'templateHash': item['templateHash'], 'parameters': params})
    expression = f"close - close[-{params['lookbackBars']}]"
    def rule(rule_id, operator, sign):
        return {'id': rule_id, 'side': 'long', 'left': {'type': 'feature', 'ref': 'closeChange'},
                'operator': operator, 'right': {'type': 'constant', 'value': sign * params['threshold']}}
    signal = {'version': 'signal_rule_engine.dsl.v3', 'direction': 'long_only',
              'anchorInput': 'primary', 'alignment': {'mode': 'exact', 'onMissing': 'unknown'},
              'featureSetCombine': {'entry': 'all', 'exit': 'any'}, 'unknownPolicy': 'no_signal',
              'featureSets': [{'inputAlias': 'primary', 'entryCombine': 'all',
                  'entryRules': [rule('entry', item['entryOperator'], item['entryThresholdSign'])],
                  'exitRules': [rule('exit', item['exitOperator'], item['exitThresholdSign'])]}]}
    workflow = StrategyStudioWorkflowDefinition.model_validate({
        'schemaVersion': 'strategy-studio-workflow.v3', 'workflowId': 'rule-template-' + binding_hash[:24],
        'name': item['name'], 'category': 'research', 'status': 'draft',
        'executionProfile': {'mode': 'backtest', 'symbol': params['symbol'], 'timeframe': params['timeframe'],
                             'timezone': params['timezone']},
        'universeSpec': {'symbols': [params['symbol']], 'primaryTimeframe': params['timeframe']},
        'outputContract': {'type': 'trade_signal_batch', 'publishable': False},
        'specLayeringMode': 'strategy_v3',
        'nodes': [
            {'nodeId': 'bars', 'type': 'source.market_bars', 'title': 'Closed primary bars',
             'config': {'symbol': params['symbol'], 'timeframe': params['timeframe'],
                        'lookbackBars': max(50, params['lookbackBars'] + 1)}},
            {'nodeId': 'features', 'type': 'feature.indicator_pack', 'title': 'Fixed-lookback close change',
             'config': {'version': 'indicator_pack.v2', 'features': [], 'derivedFeatures': {'closeChange': expression}}},
            {'nodeId': 'signal', 'type': 'decision.signal_rule_engine', 'title': 'Versioned entry and exit', 'config': signal},
            {'nodeId': 'signals', 'type': 'execution.trade_signal_batch', 'title': 'Historical signals', 'config': {}}],
        'edges': [
            {'fromNodeId': 'bars', 'toNodeId': 'features', 'toInputKey': 'bars', 'fromPath': '$.data.bars'},
            {'fromNodeId': 'features', 'toNodeId': 'signal', 'toInputKey': 'features', 'toInputAlias': 'primary', 'fromPath': '$'},
            {'fromNodeId': 'signal', 'toNodeId': 'signals', 'toInputKey': 'decision', 'fromPath': '$'}],
        'outputNodeId': 'signals', 'metadata': {'ruleIdeaTemplate': {
            'templateId': template_id, 'version': version, 'templateHash': item['templateHash'],
            'parameterBindingHash': binding_hash, 'builderVersion': BUILDER_VERSION}}})
    issues = StrategyStudioWorkflowEngine().validate(workflow)
    if any(issue.severity == 'error' for issue in issues):
        raise ValueError('Generated rule template is not supported by the installed shared workflow engine')
    definition = workflow.model_dump(mode='json', by_alias=True, exclude_none=True)
    return {'schemaVersion': TEMPLATE_SCHEMA, 'template': item, 'parameters': params,
            'parameterBindingHash': binding_hash, 'definitionHash': _hash(definition), 'definition': definition,
            'technicalValidation': 'SHARED_SCHEMA_AND_COMPILER', 'nativeJobsSubmitted': 0,
            'executionContractRequired': True, 'configurationHash': None,
            'economicValidation': 'NOT_ASSERTED', 'qualification': 'NOT_ASSERTED',
            'paperStreamingParity': 'NOT_ASSERTED'}
