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

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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
    if template_id == 'rule.first_applied_entry_cycle' and version == '1':
        return _applied_entry_template()
    if template_id == 'rule.closed_higher_timeframe' and version == '2':
        return _closed_context_v2_template()
    if template_id in _FAMILY_TEMPLATES and version == '1':
        return _family_template(template_id)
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
    for key in (*_TEMPLATES, *_FAMILY_TEMPLATES):
        item = _template(key, '1')
        items.append({name: item[name] for name in ('templateId', 'version', 'name', 'templateHash', 'runtimeModel')}
                     | {'status': 'SUPPORTED', 'track': 'RULE'}
                     | ({'nativeExecutionSupported': True, 'nativeModes': ['backtest', 'simulation'],
                         'runtimeCapability': 'APPLIED_ENTRY_FEEDBACK_AND_TYPED_POSITION_PENDING'}
                        if key == 'rule.first_applied_entry_cycle' else {})
                     | ({'status': 'PREVIEW_ONLY_EXPLICIT_SOURCES',
                         'runtimeAdapterSupport': 'EXPLICIT_SOURCE_ENVELOPES_REQUIRED',
                         'preparedHistoricalReplay': 'UNSUPPORTED_MULTI_TIMEFRAME',
                         'nativeExecutionSupported': False, 'requiredInputBindings': ['bars', 'contextBars']}
                        if key == 'rule.closed_higher_timeframe' else {}))
    native = _closed_context_v2_template()
    items.append({key: native[key] for key in ('templateId', 'version', 'name', 'templateHash', 'runtimeModel')}
                 | {'status': 'SUPPORTED', 'track': 'RULE', 'nativeExecutionSupported': True,
                    'nativeAdapterVersion': 'native-explicit-market-sources.v1'})
    return {'schemaVersion': TEMPLATE_SCHEMA, 'templates': items,
            'unsupportedFamilies': [],
            'exitSpecFamilies': ['FIXED_POINTS_EXIT', 'ATR_MULTIPLE_EXIT', 'PRIOR_LOW_REFERENCE_EXIT'],
            'signalOnlyFamilies': ['CLOCK_EVENT', 'SESSION_VWAP', 'CLOSED_HIGHER_TIMEFRAME',
                                   'FIRST_TRIGGER_SIGNAL_CYCLE'],
            'economicValidation': 'NOT_ASSERTED', 'qualification': 'NOT_ASSERTED',
            'paperStreamingParity': 'NOT_ASSERTED'}


def preview_rule_idea_template(template_id: str, version: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Validate, build and compile one definition. Does not run or save it."""
    if template_id == 'rule.closed_higher_timeframe' and version == '2':
        return _preview_closed_context_v2(parameters)
    if template_id == 'rule.first_applied_entry_cycle' and version == '1':
        return _preview_applied_entry_cycle(parameters)
    if template_id in _FAMILY_TEMPLATES:
        if version != '1':
            raise ValueError('Unsupported immutable rule idea template/version')
        return _preview_family(template_id, parameters)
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


class _SourceParameters(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    symbol: str = Field(pattern=r'^[A-Z0-9][A-Z0-9._/-]{0,31}$')
    timeframe: Literal['1m', '5m', '15m', '30m', '1h']
    timezone: str = Field(min_length=1, max_length=64)

    @field_validator('timezone')
    @classmethod
    def valid_timezone(cls, value):
        return CloseChangeParameters.valid_timezone(value)


class MarketClockParameters(_SourceParameters):
    # bar.time is defined by the installed shared formula engine in this zone.
    # Do not pretend executionProfile.timezone changes that shared semantic.
    timezone: Literal['America/New_York']
    entryTime: str = Field(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$')
    exitTime: str = Field(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$')

    @model_validator(mode='after')
    def distinct_times(self):
        if self.entryTime == self.exitTime:
            raise ValueError('entryTime and exitTime must differ')
        return self


class SessionVwapParameters(_SourceParameters):
    resetTime: str = Field(pattern=r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$')
    priceSource: Literal['close', 'hlc3']
    threshold: float = Field(ge=0, le=1_000_000_000)


class ClosedContextParameters(CloseChangeParameters):
    contextTimeframe: Literal['5m', '15m', '30m', '1h', '1d']
    contextLookbackBars: int = Field(ge=1, le=100)
    contextThreshold: float = Field(ge=0, le=1_000_000_000)

    @model_validator(mode='after')
    def strictly_slower_context(self):
        seconds = {'1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '1d': 86400}
        if seconds[self.contextTimeframe] <= seconds[self.timeframe]:
            raise ValueError('contextTimeframe must be strictly slower than the primary timeframe')
        return self


class FixedExitParameters(CloseChangeParameters):
    stopPoints: float = Field(gt=0, le=1_000_000_000)
    takeProfitRR: float = Field(gt=0, le=1000)


class AtrExitParameters(CloseChangeParameters):
    atrPeriod: int = Field(ge=1, le=100)
    atrMultiple: float = Field(gt=0, le=1000)
    takeProfitRR: float = Field(gt=0, le=1000)


class StructureExitParameters(CloseChangeParameters):
    structureLookbackBars: int = Field(ge=1, le=100)
    tickSize: float = Field(gt=0, le=1_000_000)
    stopOffsetTicks: int = Field(ge=0, le=1000)
    maxRiskPerTrade: float = Field(gt=0, le=1_000_000_000_000)
    takeProfitRR: float = Field(gt=0, le=1000)


class AppliedEntryParameters(FixedExitParameters):
    pass


_FAMILY_TEMPLATES = {
    'rule.first_applied_entry_cycle': (AppliedEntryParameters, 'First actual applied entry with single-position ownership',
        'Positive close-change remains eligible until an actual entry fill consumes the cycle; native position/pending-order admission blocks duplicates, and a later negative close-change rearms after consumption.',
        ['FIRST_TRIGGER_SINGLE_POSITION'], ['source.market_bars', 'feature.indicator_pack', 'source.execution_feedback', 'feature.row_merge', 'feature.state_machine', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.close_change_prior_low_exit': (StructureExitParameters, 'Close change with prior-low reference stop and RR target',
        'Positive close-change momentum with a stop at the minimum low of the declared prior closed-bar window minus explicit tick offset; freeze that signal reference into shared EE.',
        ['PRIOR_LOW_REFERENCE_EXIT'], ['source.market_bars', 'feature.indicator_pack', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.close_change_fixed_exit': (FixedExitParameters, 'Close change with fixed-point stop and RR target',
        'Positive close-change momentum with an explicit fixed-point hard stop and risk-reward target owned by the shared EE.',
        ['FIXED_POINTS_EXIT'], ['source.market_bars', 'feature.indicator_pack', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.close_change_atr_exit': (AtrExitParameters, 'Close change with ATR stop and RR target',
        'Positive close-change momentum with an explicit causal ATR-multiple hard stop and risk-reward target owned by the shared EE.',
        ['ATR_MULTIPLE_EXIT'], ['source.market_bars', 'feature.indicator_pack', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.market_clock': (MarketClockParameters, 'Explicit New York bar-label clock events',
        'Enter on a bar labelled entryTime; exit on a bar labelled exitTime in America/New_York.',
        ['CLOCK_EVENT'], ['source.market_bars', 'feature.indicator_pack', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.session_vwap': (SessionVwapParameters, 'Session VWAP displacement',
        'Enter above causal session VWAP plus the price threshold; exit below VWAP minus the threshold.',
        ['SESSION_VWAP'], ['source.market_bars', 'feature.indicator_pack', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.closed_higher_timeframe': (ClosedContextParameters, 'Close change with closed slower context',
        'Enter on positive primary close change only when the latest available closed context change is positive; exit on negative primary change.',
        ['CLOSED_HIGHER_TIMEFRAME'], ['source.market_bars', 'feature.indicator_pack', 'feature.asof_join', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
    'rule.first_trigger_cycle': (CloseChangeParameters, 'First trigger in a canonical signal cycle',
        'From canonical FLAT emit the first positive close-change entry, ignore repeats until a negative close-change exit, then rearm.',
        ['FIRST_TRIGGER_SIGNAL_CYCLE'], ['source.market_bars', 'feature.indicator_pack', 'feature.state_machine', 'decision.signal_rule_engine', 'execution.trade_signal_batch']),
}


def _family_template(template_id):
    schema, name, hypothesis, families, nodes = _FAMILY_TEMPLATES[template_id]
    item = dict(schemaVersion=TEMPLATE_SCHEMA, templateId=template_id, version='1',
                builderVersion='causal-rule-families.1', name=name, hypothesis=hypothesis,
                direction='long_only', unknownPolicy='no_signal', thresholdUnit='PRICE',
                families=families, requiredNodes=nodes, runtimeModel='HISTORICAL_BAR_END',
                semanticVerification='SHARED_ENGINE_SIGNAL_REPLAY',
                parameterSchema=schema.model_json_schema(),
                positionScope='SIGNAL_INTENT_ONLY_NOT_BROKER_POSITION',
                configurationHashIncludes='Native admission must additionally bind source/window/economics/Risk/EE/fill')
    if template_id in {'rule.close_change_fixed_exit', 'rule.close_change_atr_exit', 'rule.close_change_prior_low_exit'}:
        item['semanticVerification'] = 'SHARED_ENGINE_SIGNAL_AND_PREPARED_ECONOMIC_REPLAY'
        item['exitOwner'] = 'SHARED_STRATEGY_EXIT_LIFECYCLE_V3'
    if template_id == 'rule.market_clock':
        item['clockSemantic'] = 'EXACT_BAR_LABEL_NEW_YORK_EVALUATED_WHEN_BAR_CLOSED_NO_MISSING_BAR_CATCHUP'
    if template_id == 'rule.first_trigger_cycle':
        item['stateOrigin'] = 'CANONICAL_FLAT_FROM_FIXED_TRACEABLE_SOURCE_ORIGIN_NO_SLIDING_WARMUP'
    if template_id == 'rule.closed_higher_timeframe':
        item['contextSemantic'] = 'BACKWARD_ASOF_CLOSED_ON_TIME_CONTEXT_ONLY'
        item['availabilityRestriction'] = 'UNKNOWN_OR_LATE_SOURCE_CLOCK_REJECTED_REQUIRES_AVAILABLE_BY_BAR_END'
        item['requiredInputBindings'] = ['bars', 'contextBars']
        item['runtimeAdapterSupport'] = 'EXPLICIT_SOURCE_ENVELOPES_REQUIRED'
        item['nativeExecutionSupported'] = False
        item['preparedHistoricalReplay'] = 'UNSUPPORTED_MULTI_TIMEFRAME'
        item['executionWarning'] = 'Shared graph replay requires explicit source envelopes; single-timeframe prepared historical adapter cannot execute this definition.'
    item['templateHash'] = _hash(item)
    return item


def _rule(rule_id, alias, operator='is_true', value=True):
    return {'id': rule_id, 'side': 'long', 'left': {'type': 'feature', 'ref': alias},
            'operator': operator, 'right': {'type': 'constant', 'value': value}}


def _edge(source, target, key, alias=None, path='$'):
    result = {'fromNodeId': source, 'toNodeId': target, 'toInputKey': key, 'fromPath': path}
    if alias is not None:
        result['toInputAlias'] = alias
    return result


def _feature_node(node_id, expression):
    return {'nodeId': node_id, 'type': 'feature.indicator_pack', 'title': 'Shared causal features',
            'config': {'version': 'indicator_pack.v2', 'features': [], 'derivedFeatures': expression}}


def _bar_node(node_id, params, timeframe=None, lookback=None):
    return {'nodeId': node_id, 'type': 'source.market_bars', 'title': 'Closed source bars',
            'config': {'symbol': params['symbol'], 'timeframe': timeframe or params['timeframe'],
                       'lookbackBars': max(50, (lookback or params.get('lookbackBars', 1)) + 1)}}


def _preview_family(template_id, parameters):
    item = _family_template(template_id)
    params = _FAMILY_TEMPLATES[template_id][0].model_validate(parameters).model_dump(mode='json')
    binding_hash = _hash({'templateHash': item['templateHash'], 'parameters': params})
    if template_id in {'rule.close_change_fixed_exit', 'rule.close_change_atr_exit', 'rule.close_change_prior_low_exit'}:
        return _preview_close_change_exit(item, params, binding_hash)
    nodes = [_bar_node('bars', params)]
    edges = [_edge('bars', 'features', 'bars', path='$.data.bars')]
    upstream = 'features'
    if template_id == 'rule.market_clock':
        nodes.append(_feature_node('features', {
            'entryClock': f"time == '{params['entryTime']}'", 'exitClock': f"time == '{params['exitTime']}'"}))
        entry, exit_ = [_rule('entryClock', 'entryClock')], [_rule('exitClock', 'exitClock')]
    elif template_id == 'rule.session_vwap':
        node = _feature_node('features', {'vwapDisplacement': 'close - sessionVwap'})
        node['config']['features'] = [{'type': 'session_vwap', 'inputs': {'source': params['priceSource']},
            'params': {'sessionTimezone': params['timezone'], 'resetTime': params['resetTime']}, 'outputs': ['sessionVwap']}]
        nodes.append(node)
        entry = [_rule('entryVwap', 'vwapDisplacement', 'gt', params['threshold'])]
        exit_ = [_rule('exitVwap', 'vwapDisplacement', 'lt', -params['threshold'])]
    else:
        nodes.append(_feature_node('features', {'closeChange': f"close - close[-{params['lookbackBars']}]"}))
        entry = [_rule('entryChange', 'closeChange', 'gt', params['threshold'])]
        exit_ = [_rule('exitChange', 'closeChange', 'lt', -params['threshold'])]
        if template_id == 'rule.closed_higher_timeframe':
            nodes[0]['config'].update(requireExplicitRuntimeInput=True, requireAvailabilityAtBarEnd=True)
            context_ref = 'ctx_' + params['contextTimeframe'] + '__contextChange'
            nodes.extend([_bar_node('contextBars', params, params['contextTimeframe'], params['contextLookbackBars']),
                _feature_node('contextFeatures', {'contextChange': f"close - close[-{params['contextLookbackBars']}]"}),
                {'nodeId': 'closedContext', 'type': 'feature.asof_join', 'title': 'Available closed slower context',
                 'config': {'version': 'feature_asof_join.v1', 'leftTime': 'end', 'rightTime': 'end',
                    'direction': 'backward', 'allowExactMatches': True, 'requireClosed': True,
                    'partitionBy': ['symbol'], 'prefixByTimeframe': True, 'prefixLeading': 'ctx_',
                    'prefixSeparator': '__', 'missingMatchPolicy': 'null',
                    'outputFeatures': ['closeChange', context_ref]}}])
            next(n for n in nodes if n['nodeId'] == 'contextBars')['config'].update(requireExplicitRuntimeInput=True, requireAvailabilityAtBarEnd=True)
            edges.extend([_edge('contextBars', 'contextFeatures', 'bars', path='$.data.bars'),
                _edge('features', 'closedContext', 'primary'), _edge('contextFeatures', 'closedContext', 'contextFeatures')])
            upstream = 'closedContext'
            entry.append(_rule('closedContextChange', context_ref, 'gt', params['contextThreshold']))
        else:
            # This state machine models signal intent only. A fill may be rejected
            # by Risk; broker position ownership stays with the existing runtime.
            nodes.append({'nodeId': 'cycle', 'type': 'feature.state_machine', 'title': 'Canonical first signal cycle',
                'config': {'version': 'feature_state_machine.v1', 'partitionBy': ['symbol'], 'orderBy': 'timestamp',
                    'evaluation': {'trigger': 'bar_close', 'transitionPolicy': 'first_match',
                        'assignments': 'simultaneous', 'nullConditionPolicy': 'false'},
                    'machines': [{'id': 'intent', 'initialState': 'FLAT', 'variables': {}, 'transitions': [
                        {'id': 'enter', 'from': 'FLAT', 'to': 'LONG', 'when': f"closeChange > {params['threshold']!r}"},
                        {'id': 'exit', 'from': 'LONG', 'to': 'FLAT', 'when': f"closeChange < {-params['threshold']!r}"}]}],
                    'exports': {'firstEntry': "machine.intent.lastTransitionId == 'enter'",
                                'cycleExit': "machine.intent.lastTransitionId == 'exit'"}}})
            edges.append(_edge('features', 'cycle', 'features'))
            upstream = 'cycle'
            entry, exit_ = [_rule('firstEntry', 'firstEntry')], [_rule('cycleExit', 'cycleExit')]
    signal = {'version': 'signal_rule_engine.dsl.v3', 'direction': 'long_only', 'anchorInput': 'primary',
        'alignment': {'mode': 'exact', 'onMissing': 'unknown'}, 'featureSetCombine': {'entry': 'all', 'exit': 'any'},
        'unknownPolicy': 'no_signal', 'featureSets': [{'inputAlias': 'primary', 'entryCombine': 'all',
                                                    'entryRules': entry, 'exitRules': exit_}]}
    nodes.extend([{'nodeId': 'signal', 'type': 'decision.signal_rule_engine', 'title': 'Shared signal rules', 'config': signal},
                  {'nodeId': 'signals', 'type': 'execution.trade_signal_batch', 'title': 'Historical signals', 'config': {}}])
    edges.extend([_edge(upstream, 'signal', 'features', 'primary'), _edge('signal', 'signals', 'decision')])
    workflow = StrategyStudioWorkflowDefinition.model_validate({
        'schemaVersion': 'strategy-studio-workflow.v3', 'workflowId': 'rule-template-' + binding_hash[:24],
        'name': item['name'], 'category': 'research', 'status': 'draft',
        'executionProfile': {'mode': 'backtest', 'symbol': params['symbol'], 'timeframe': params['timeframe'], 'timezone': params['timezone']},
        'universeSpec': {'symbols': [params['symbol']], 'primaryTimeframe': params['timeframe']},
        'outputContract': {'type': 'trade_signal_batch', 'publishable': False}, 'specLayeringMode': 'strategy_v3',
        # Canonical syntactic shells also satisfy Studio's stricter schema.
        # Empty rules are unbound assumptions, never approval to execute.
        'runtimeSpecs': {'riskSpec': {'schemaVersion': 'strategy-risk-overlay.v3', 'rules': []},
                         'eeSpec': {'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': []}},
        **({'runtimeSemanticsSpec': {
            'schemaVersion': 'runtime_semantics.v1', 'featureOwner': 'stage_graph', 'signalOwner': 'stage_graph',
            'riskOwner': 'risk_management_spec', 'exitOwner': 'exit_engine_spec',
            'statefulFeatureRuntime': {'checkpointScope': 'deployment_node_partition', 'outOfOrderPolicy': 'fail',
                'gapPolicy': 'require_replay', 'versionMismatchPolicy': 'require_replay'}}}
           if template_id == 'rule.first_trigger_cycle' else {}),
        'nodes': nodes, 'edges': edges, 'outputNodeId': 'signals', 'metadata': {'ruleIdeaTemplate': {
            'templateId': template_id, 'version': '1', 'templateHash': item['templateHash'],
            'parameterBindingHash': binding_hash, 'builderVersion': item['builderVersion']}}})
    issues = StrategyStudioWorkflowEngine().validate(workflow)
    if any(issue.severity == 'error' for issue in issues):
        raise ValueError('Generated rule template is not supported by the installed shared workflow engine: ' +
                         '; '.join(issue.message for issue in issues if issue.severity == 'error'))
    definition = workflow.model_dump(mode='json', by_alias=True, exclude_none=True)
    return {'schemaVersion': TEMPLATE_SCHEMA, 'template': item, 'parameters': params,
            'parameterBindingHash': binding_hash, 'definitionHash': _hash(definition), 'definition': definition,
            'technicalValidation': 'SHARED_SCHEMA_AND_COMPILER', 'nativeJobsSubmitted': 0,
            'executionContractRequired': True, 'configurationHash': None,
            'economicValidation': 'NOT_ASSERTED', 'qualification': 'NOT_ASSERTED', 'paperStreamingParity': 'NOT_ASSERTED',
            **({'nativeExecutionSupported': False} if template_id == 'rule.closed_higher_timeframe' else {})}



def _preview_close_change_exit(item, params, binding_hash):
    base_params = {key: params[key] for key in CloseChangeParameters.model_fields}
    result = preview_rule_idea_template('rule.close_change_momentum', '1', base_params)
    definition = result['definition']
    definition['workflowId'] = 'rule-template-' + binding_hash[:24]
    definition['name'] = item['name']
    if item['templateId'] == 'rule.close_change_fixed_exit':
        semantic = 'hard_stop.fixed_points'
        trigger = {'mode': 'fixed_points', 'unit': 'points', 'value': params['stopPoints']}
    elif item['templateId'] == 'rule.close_change_atr_exit':
        semantic = 'hard_stop.atr_multiple'
        trigger = {'mode': 'atr_multiple', 'unit': 'atr', 'value': params['atrMultiple'], 'atrPeriod': params['atrPeriod']}
        definition['nodes'][0]['config']['lookbackBars'] = max(50, params['lookbackBars'] + 1, params['atrPeriod'] + 1)
    else:
        semantic = 'hard_stop.reference_price'
        trigger = {'mode': 'reference_price', 'reference': 'structureExtreme',
                   'tickSize': params['tickSize'], 'offsetTicks': params['stopOffsetTicks']}
        definition['nodes'][0]['config']['lookbackBars'] = max(50, params['lookbackBars'] + 1, params['structureLookbackBars'] + 1)
        feature = next(n for n in definition['nodes'] if n['nodeId'] == 'features')
        feature['config']['derivedFeatures']['structureExtreme'] = f"lowest(low, {params['structureLookbackBars']})[-1]"
        signal = next(n for n in definition['nodes'] if n['nodeId'] == 'signal')
        signal['config']['signalTemplate'] = {'referenceLevels': {
            'structureExtreme': {'type': 'feature', 'ref': 'structureExtreme'}}}
    definition['runtimeSpecs'] = {
        'riskSpec': {'schemaVersion': 'strategy-risk-overlay.v3', 'rules': []},
        'eeSpec': {'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [
            {'ruleId': 'template-stop', 'layer': 'risk', 'semantic': semantic, 'enabled': True, 'triggerParams': trigger},
            {'ruleId': 'template-target', 'layer': 'profit', 'semantic': 'take_profit.rr', 'enabled': True,
             'triggerParams': {'mode': 'risk_reward', 'rr': params['takeProfitRR']}}]}}
    if item['templateId'] == 'rule.close_change_prior_low_exit':
        definition['runtimeSpecs']['riskSpec']['rules'] = [{
            'ruleId': 'template-reference-risk', 'ruleType': 'max_risk_per_trade', 'subjectScope': 'order_intent',
            'phase': 'pre_trade', 'action': 'block', 'hardConstraint': True,
            'params': {'maxRiskPerTrade': params['maxRiskPerTrade']}}]
    definition['metadata']['ruleIdeaTemplate'] = {key: item[key] for key in ('templateId', 'version', 'templateHash', 'builderVersion')}
    definition['metadata']['ruleIdeaTemplate']['parameterBindingHash'] = binding_hash
    workflow = StrategyStudioWorkflowDefinition.model_validate(definition)
    issues = StrategyStudioWorkflowEngine().validate(workflow)
    if any(issue.severity == 'error' for issue in issues):
        raise ValueError('Generated exit template is not supported by the installed shared workflow engine: ' +
                         '; '.join(issue.message for issue in issues if issue.severity == 'error'))
    definition = workflow.model_dump(mode='json', by_alias=True, exclude_none=True)
    result.update(template=item, parameters=params, parameterBindingHash=binding_hash,
                  definition=definition, definitionHash=_hash(definition))
    return result



def _closed_context_v2_template():
    item = _family_template('rule.closed_higher_timeframe')
    item.update(version='2', builderVersion='causal-native-rule-families.2',
        name='Available closed slower context with native source binding',
        contextSemantic='BACKWARD_ASOF_CLOSED_ACTUAL_AVAILABILITY',
        availabilityRestriction='UNKNOWN_CLOCK_REJECTED_LATE_AND_REVISION_CLOCK_PROPAGATED',
        nativeExecutionSupported=True, nativeAdapterVersion='native-explicit-market-sources.v1',
        preparedHistoricalReplay='UNSUPPORTED_MULTI_TIMEFRAME',
        runtimeAdapterSupport='NATIVE_BACKTEST_SIMULATION_EXPLICIT_SOURCES',
        executionWarning='Native Backtest/Simulation adapter required; prepared Report and local live/Paper adapters remain separate capabilities.')
    item.pop('templateHash', None)
    item['templateHash'] = _hash(item)
    return item


def _preview_closed_context_v2(parameters):
    result = _preview_family('rule.closed_higher_timeframe', parameters)
    item, params = _closed_context_v2_template(), result['parameters']
    binding = _hash({'templateHash': item['templateHash'], 'parameters': params})
    definition = result['definition']
    definition['workflowId'] = 'rule-template-' + binding[:24]
    definition['name'] = item['name']
    for node in definition['nodes']:
        if node['type'] == 'source.market_bars':
            node['config'].update(requireAvailabilityAtBarEnd=False, requireCausalSourceClocks=True)
        if node['type'] == 'feature.indicator_pack':
            node['config']['preserveSourceAvailability'] = True
        if node['type'] == 'decision.signal_rule_engine':
            node['config']['requireCausalAvailability'] = True
    definition['metadata']['ruleIdeaTemplate'] = {key: item[key] for key in ('templateId', 'version', 'templateHash', 'builderVersion')}
    definition['metadata']['ruleIdeaTemplate']['parameterBindingHash'] = binding
    _validate_generated_definition(definition)
    result.update(template=item, definition=definition, parameterBindingHash=binding,
                  definitionHash=_hash(definition), nativeExecutionSupported=True)
    return result


def _validate_generated_definition(definition):
    workflow = StrategyStudioWorkflowDefinition.model_validate(definition)
    errors = [i for i in StrategyStudioWorkflowEngine().validate(workflow) if i.severity == 'error']
    if errors:
        raise ValueError('Generated native template invalid: ' + '; '.join(i.message for i in errors))


def _preview_applied_entry_cycle(parameters):
    key = 'rule.first_applied_entry_cycle'
    params = AppliedEntryParameters.model_validate(parameters).model_dump(mode='json')
    item = _applied_entry_template()
    binding = _hash({'templateHash': item['templateHash'], 'parameters': params})
    base = _preview_family('rule.close_change_fixed_exit', params)
    definition = base['definition']
    definition.update(workflowId='rule-template-' + binding[:24], name=item['name'],
        workflowConfig={'stateful': True, 'evaluationMode': 'stateful_bar'},
        runtimeSemanticsSpec={'schemaVersion': 'runtime_semantics.v1', 'featureOwner': 'stage_graph', 'signalOwner': 'stage_graph',
            'riskOwner': 'risk_management_spec', 'exitOwner': 'exit_engine_spec',
            'statefulFeatureRuntime': {'checkpointScope': 'deployment_node_partition', 'outOfOrderPolicy': 'fail',
                'gapPolicy': 'require_replay', 'versionMismatchPolicy': 'require_replay'}})
    definition['nodes'].extend([
        {'nodeId': 'fills', 'type': 'source.execution_feedback', 'title': 'Actual applied entries only', 'config': {'version': 'execution_feedback.v1'}},
        {'nodeId': 'ledgerFeatures', 'type': 'feature.row_merge', 'title': 'Exact source/feedback decision clock',
         'config': {'version': 'row_merge.v1', 'primaryInputAlias': 'market', 'joinKeys': ['symbol', 'timestamp'],
            'collisionPolicy': 'error', 'missingRowPolicy': 'error', 'inputs': [
                {'inputAlias': 'market', 'select': [{'field': name} for name in ['open', 'high', 'low', 'close', 'volume', 'timeframe', 'closeChange']]},
                {'inputAlias': 'fills', 'select': [{'field': 'entryFillRefs'}, {'field': 'entryFillSequence'}]}]}},
        {'nodeId': 'appliedCycle', 'type': 'feature.state_machine', 'title': 'Consume applied fill and explicitly rearm',
         'config': {'version': 'feature_state_machine.v1', 'partitionBy': ['symbol'], 'orderBy': 'timestamp',
            'evaluation': {'trigger': 'bar_close', 'transitionPolicy': 'first_match', 'assignments': 'simultaneous', 'nullConditionPolicy': 'false'},
            'machines': [{'id': 'cycle', 'initialState': 'ARMED', 'variables': {'seen': {'type': 'number', 'initial': 0}},
                'transitions': [
                    {'id': 'consumeApplied', 'from': '*', 'to': 'USED', 'priority': 100,
                     'when': 'entryFillSequence > seen', 'set': {'seen': 'entryFillSequence'}},
                    {'id': 'rearm', 'from': 'USED', 'to': 'ARMED', 'priority': 0,
                     'when': f"entryFillSequence <= seen and closeChange < {-params['threshold']!r}"}]}],
            'exports': {'appliedEntryReady': f"machine.cycle.state == 'ARMED' and closeChange > {params['threshold']!r}"}}}])
    definition['edges'] = [e for e in definition['edges'] if not (e['fromNodeId'] == 'features' and e['toNodeId'] == 'signal')]
    definition['edges'].extend([_edge('features', 'ledgerFeatures', 'features', 'market'),
        _edge('fills', 'ledgerFeatures', 'features', 'fills'), _edge('ledgerFeatures', 'appliedCycle', 'features'),
        _edge('appliedCycle', 'signal', 'features', 'primary')])
    signal = next(n for n in definition['nodes'] if n['nodeId'] == 'signal')['config']
    signal['entryExecutionGate'] = 'flat_no_pending.v1'
    signal['featureSets'][0]['entryRules'] = [_rule('actualEntryCycle', 'appliedEntryReady')]
    signal['signalTemplate'] = {'metadata': {'executionFeedbackRef': {'type': 'constant', 'value': 'template:' + binding}}}
    definition['metadata']['ruleIdeaTemplate'] = {name: item[name] for name in ('templateId', 'version', 'templateHash', 'builderVersion')}
    definition['metadata']['ruleIdeaTemplate']['parameterBindingHash'] = binding
    _validate_generated_definition(definition)
    base.update(template=item, parameters=params, definition=definition, definitionHash=_hash(definition),
                parameterBindingHash=binding, nativeExecutionSupported=True)
    return base


def _applied_entry_template():
    item = _family_template('rule.first_applied_entry_cycle')
    item.update(builderVersion='causal-native-rule-families.2', nativeExecutionSupported=True,
        positionScope='NATIVE_APPLIED_POSITION_AND_PENDING_ORDER_LEDGER',
        stateOrigin='CANONICAL_ARMED_FIXED_SOURCE_ORIGIN_AND_SHARED_CHECKPOINT',
        feedbackVisibility='APPLIED_ENTRY_NEXT_DECISION_BAR',
        nativeModes=['backtest', 'simulation'], preparedHistoricalReplay='UNSUPPORTED_EXECUTION_FEEDBACK',
        requiredExecutionCapabilities=['execution.applied_entry_feedback.v1', 'execution.native_position_pending_snapshot.v1'],
        executionWarning='Historical native Backtest/Simulation only; no live/Paper provider asserted.')
    item.pop('templateHash', None)
    item['templateHash'] = _hash(item)
    return item
