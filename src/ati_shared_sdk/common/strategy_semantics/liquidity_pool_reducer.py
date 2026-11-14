"""Pure bounded liquidity reducer. State-machine owner supplies validated bar index.

No clocks, partitioning, checkpoint transport, IO or trade execution live here.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal
import math

VERSION = 'liquidity_level_lifecycle.v1'
DEFAULT_CONFIG = {
    'version': VERSION, 'eventsField': 'levelEvents', 'atrField': 'atr',
    'capacityPerSide': 25, 'maxAgeBars': 500, 'equalityAtrMultiplier': 0.1,
    'minimumSweepDepthAtr': 0.0, 'sourcePriority': [0, 1, 2, 3],
    'trendSources': [0, 1, 2, 3], 'reversalSources': [1, 2, 3],
    'mergeIncomingSource': 0, 'mergeExistingSources': [0, 1],
    'mergePromotedSource': 1, 'mergeKindBySide': {'1': 'EQH', '-1': 'EQL'},
    'maxEventsPerBar': 64,
}
OUTPUTS = ('liquidityValue', 'liquidityLevels', 'liquidityUpSource',
           'liquidityDownSource', 'liquidityReversalUpSource',
           'liquidityReversalDownSource', 'liquidityRawBuySideSweep',
           'liquidityRawSellSideSweep')
_LEVEL_FIELDS = {'level', 'originBarIndex', 'side', 'sourceClass', 'kind', 'ordinal'}
_EVENT_FIELDS = _LEVEL_FIELDS - {'ordinal'}


def _integer(value, name, minimum=0, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f'{name} must be an integer in range')
    return value


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError(f'{name} must be finite numeric data')
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f'{name} must be finite numeric data') from None
    if not math.isfinite(result):
        raise ValueError(f'{name} must be finite numeric data')
    return result


def _label(value, name):
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError(f'{name} must be a bounded string')
    return value


def compile_liquidity_level_config(config):
    if not isinstance(config, Mapping) or set(config) - set(DEFAULT_CONFIG):
        raise ValueError('invalid liquidity configuration fields')
    spec = deepcopy(DEFAULT_CONFIG)
    spec.update(deepcopy(dict(config)))
    if spec['version'] != VERSION:
        raise ValueError('unsupported liquidity version')
    for key in ('eventsField', 'atrField'):
        if not isinstance(spec[key], str) or not spec[key].strip():
            raise ValueError(f'{key} must be a nonempty field name')
    for key, maximum in (('capacityPerSide', 1000), ('maxEventsPerBar', 1024)):
        _integer(spec[key], key, 1, maximum)
    _integer(spec['maxAgeBars'], 'maxAgeBars', 0, 1000000)
    for key in ('equalityAtrMultiplier', 'minimumSweepDepthAtr'):
        if isinstance(spec[key], bool) or not isinstance(spec[key], (int, float)):
            raise ValueError(f'{key} must be numeric configuration')
        spec[key] = _number(spec[key], key)
        if spec[key] < 0:
            raise ValueError(f'{key} must be nonnegative')
    for key in ('sourcePriority', 'trendSources', 'reversalSources', 'mergeExistingSources'):
        values = spec[key]
        if not isinstance(values, list) or len(values) > 64:
            raise ValueError(f'{key} must be a bounded list')
        for value in values:
            _integer(value, key, 0, 1000000)
        if len(set(values)) != len(values):
            raise ValueError(f'{key} contains duplicate sources')
    sources = set(spec['sourcePriority'])
    if not sources:
        raise ValueError('sourcePriority cannot be empty')
    for key in ('trendSources', 'reversalSources', 'mergeExistingSources'):
        if not set(spec[key]) <= sources:
            raise ValueError(f'{key} contains an undeclared source')
    for key in ('mergeIncomingSource', 'mergePromotedSource'):
        _integer(spec[key], key, 0, 1000000)
        if spec[key] not in sources:
            raise ValueError(f'{key} contains an undeclared source')
    kinds = spec['mergeKindBySide']
    if not isinstance(kinds, Mapping) or set(kinds) != {'1', '-1'}:
        raise ValueError('mergeKindBySide must contain exactly both sides')
    for value in kinds.values():
        _label(value, 'merge kind')
    return spec


def initialize_liquidity_state():
    return {'levels': [], 'nextOrdinal': 0}


def _validate_level(level, spec, bar_index, *, event=False):
    if not isinstance(level, Mapping) or set(level) != (_EVENT_FIELDS if event else _LEVEL_FIELDS):
        raise ValueError('invalid liquidity level fields')
    if level['level'] is None and event:
        pass
    else:
        _number(level['level'], 'level')
    _integer(level['originBarIndex'], 'originBarIndex', 0)
    if level['originBarIndex'] > bar_index:
        raise ValueError('future liquidity origin')
    _integer(level['side'], 'side', -1, 1)
    if level['side'] not in (-1, 1):
        raise ValueError('invalid side')
    _integer(level['sourceClass'], 'sourceClass', 0, 1000000)
    if level['sourceClass'] not in spec['sourcePriority']:
        raise ValueError('undeclared sourceClass')
    _label(level['kind'], 'kind')
    if not event:
        _integer(level['ordinal'], 'ordinal')


def validate_liquidity_state(state, spec, bar_index):
    spec = compile_liquidity_level_config(spec)
    _integer(bar_index, 'bar_index', -1, 2**53 - 1)
    if not isinstance(state, Mapping) or set(state) != {'levels', 'nextOrdinal'}:
        raise ValueError('invalid liquidity state fields')
    _integer(state['nextOrdinal'], 'nextOrdinal')
    levels = state['levels']
    if not isinstance(levels, list) or len(levels) > 2 * spec['capacityPerSide']:
        raise ValueError('invalid liquidity levels capacity')
    last = -1
    counts = {1: 0, -1: 0}
    for level in levels:
        _validate_level(level, spec, bar_index)
        if not last < level['ordinal'] < state['nextOrdinal']:
            raise ValueError('invalid liquidity ordinal sequence')
        last = level['ordinal']
        counts[level['side']] += 1
    if any(count > spec['capacityPerSide'] for count in counts.values()):
        raise ValueError('liquidity per-side capacity exceeded')


def step_liquidity_state(state, row, spec, bar_index):
    spec = compile_liquidity_level_config(spec)
    _integer(bar_index, 'bar_index', 0, 2**53 - 1)
    validate_liquidity_state(state, spec, bar_index - 1)
    if not isinstance(row, Mapping):
        raise ValueError('row must be a mapping')
    high, low, close = (_number(row.get(key), key) for key in ('high', 'low', 'close'))
    if low > high or not low <= close <= high:
        raise ValueError('invalid bar price bounds')
    if spec['atrField'] not in row or spec['eventsField'] not in row:
        raise ValueError('required liquidity input column missing')
    raw_atr = row[spec['atrField']]
    atr = None if raw_atr is None else _number(raw_atr, 'atr')
    if atr is not None and atr < 0:
        raise ValueError('atr must be nonnegative')
    events = row[spec['eventsField']]
    if not isinstance(events, list) or len(events) > spec['maxEventsPerBar']:
        raise ValueError('invalid liquidity events')
    # Validate every event before touching even the private copy.
    for event in events:
        _validate_level(event, spec, bar_index, event=True)
    result = deepcopy(dict(state))
    levels = result['levels']
    for level in levels:
        level['level'] = _number(level['level'], 'level')
    for event in events:
        if event['level'] is None:
            continue
        incoming = deepcopy(dict(event))
        incoming['level'] = _number(incoming['level'], 'level')
        merged = False
        if incoming['sourceClass'] == spec['mergeIncomingSource'] and atr is not None:
            for old in levels:
                if (old['side'] == incoming['side']
                        and old['sourceClass'] in spec['mergeExistingSources']
                        and abs(old['level'] - incoming['level']) <= spec['equalityAtrMultiplier'] * atr):
                    old['level'] = (max if old['side'] == 1 else min)(old['level'], incoming['level'])
                    old['sourceClass'] = spec['mergePromotedSource']
                    old['kind'] = spec['mergeKindBySide'][str(old['side'])]
                    merged = True
                    break
        if not merged:
            incoming['ordinal'] = result['nextOrdinal']
            result['nextOrdinal'] += 1
            levels.append(incoming)
            same_side = [level for level in levels if level['side'] == incoming['side']]
            if len(same_side) > spec['capacityPerSide']:
                levels.remove(same_side[0])
    value = {'up': -1, 'down': -1, 'revUp': -1, 'revDown': -1, 'evBsl': False, 'evSsl': False}
    chosen = {key: None for key in ('up', 'down', 'revUp', 'revDown')}
    ranks = {source: rank for rank, source in enumerate(spec['sourcePriority'])}
    for old in reversed(levels[:]):
        side, price = old['side'], old['level']
        crossed = high > price if side == 1 else low < price
        swept = crossed and (close < price if side == 1 else close > price)
        if swept:
            value['evBsl' if side == 1 else 'evSsl'] = True
            depth = high - price if side == 1 else price - low
            if atr is not None and depth >= spec['minimumSweepDepthAtr'] * atr:
                for name, mask in ((('down' if side == 1 else 'up'), spec['trendSources']),
                                   (('revDown' if side == 1 else 'revUp'), spec['reversalSources'])):
                    previous = chosen[name]
                    if old['sourceClass'] in mask and (previous is None or ranks[old['sourceClass']] > ranks[previous['sourceClass']]):
                        chosen[name] = deepcopy(old)
                        value[name] = old['sourceClass']
        if crossed or bar_index - old['originBarIndex'] > spec['maxAgeBars']:
            levels.remove(old)
    for name, level in chosen.items():
        value[name + 'Level'] = level
        value[name + 'Order'] = -1 if level is None else level['ordinal']
    validate_liquidity_state(result, spec, bar_index)
    outputs = dict(zip(OUTPUTS, (value, deepcopy(levels), value['up'], value['down'],
                                value['revUp'], value['revDown'], value['evBsl'], value['evSsl'])))
    return result, outputs
