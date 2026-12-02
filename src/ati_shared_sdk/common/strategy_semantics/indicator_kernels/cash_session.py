"""Causal US cash-session features computed from observed one-minute bars."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from math import ceil, isfinite
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule

from ..feature_frame import parse_utc_timestamp
from ..price_distribution import PriceBinningSpec, contribution_for_bar
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel


MINUTE = timedelta(minutes=1)
NEW_YORK = ZoneInfo('America/New_York')
OHLC = tuple(InputPortDefinition(field, default_ref=f'bar.{field}', allowed_refs=(f'bar.{field}',))
             for field in ('open', 'high', 'low', 'close'))


@lru_cache(maxsize=16)
def _schedule(year):
    profile = exact_session_profile('US_EQUITIES', 'RTH', 'etf.SPY', '1m')
    days = exact_session_schedule(profile, 'etf.SPY', datetime(year, 1, 1, tzinfo=UTC),
                                  datetime(year, 12, 31, 23, 59, tzinfo=UTC))['sessions']
    previous = None
    schedule = {}
    for day in days:
        label = date.fromisoformat(day['date'])
        schedule[label] = (day['sessionOpen'], day['sessionClose'], previous)
        previous = label
    return schedule


def cash_session_windows(start, end):
    """Yield exchange cash windows touching the requested time interval."""
    for year in range(start.astimezone(NEW_YORK).year, end.astimezone(NEW_YORK).year + 1):
        for opened, closed, _ in _schedule(year).values():
            if start < closed and opened <= end:
                yield opened, closed


@lru_cache(maxsize=2048)
def next_cash_close_after_session(day):
    """Return the next actual cash close for an exchange session date."""
    sessions = _schedule(day.year)
    if day not in sessions:
        return None
    next_day = min((item for item in sessions if item > day), default=None)
    if next_day is not None:
        return sessions[next_day][1]
    following = _schedule(day.year + 1)
    return following[min(following)][1]


def next_cash_close_after_entry(entered):
    day = entered.astimezone(NEW_YORK).date()
    session = _schedule(day.year).get(day)
    if session is None or entered != session[1]:
        return None
    return next_cash_close_after_session(day)


def _minutes(context, state):
    for row in context.rows:
        if (row.get('timeframe') or row.get('interval') or context.variables.get('timeframe')) != '1m':
            raise ValueError('US cash-session features require 1m source bars')
        opened = parse_utc_timestamp(row.get('start') or row.get('timestamp'), path='bar.start')
        closed = opened + MINUTE
        if any(row[key] is not True for key in ('closed', 'confirmed', 'is_closed', 'isClosed') if key in row):
            raise ValueError('US cash-session features require closed minute bars')
        if opened.second or opened.microsecond or (row.get('end') is not None and
                parse_utc_timestamp(row['end'], path='bar.end') != closed):
            raise ValueError('US cash-session features require minute-aligned source bars')
        if state.get('last_open') is not None and opened <= state['last_open']:
            raise ValueError('US cash-session minute bars must be strictly ordered')
        state['last_open'] = opened
        day = opened.astimezone(NEW_YORK).date()
        session = _schedule(day.year).get(day)
        if session is None or not session[0] <= opened < session[1]:
            yield None
            continue
        session_open, session_close, previous_day = session
        if previous_day is None:
            previous_day = max(_schedule(day.year - 1), default=None)
        yield day.isoformat(), opened, closed, session_open, session_close, (
            previous_day.isoformat() if previous_day is not None else None)


def _ohlc(inputs, index):
    numbers = tuple(inputs[field][index] for field in ('open', 'high', 'low', 'close'))
    if any(type(value) not in (int, float) or not isfinite(value) for value in numbers):
        raise ValueError('US cash-session features require finite OHLC')
    opened, high, low, closed = numbers
    if not low <= min(opened, closed) <= max(opened, closed) <= high:
        raise ValueError('US cash-session minute OHLC is inconsistent')
    return opened, high, low, closed


def _session_ohlc(context, inputs, parameters):
    state = context.replay_state if context.replay_state is not None else {}
    result = {field: [] for field in ('open', 'high', 'low', 'close', 'ibs')}
    for index, minute in enumerate(_minutes(context, state)):
        values = (None,) * len(result)
        if minute is not None:
            day, opened, closed, session_open, session_close, _ = minute
            price_open, high, low, price_close = _ohlc(inputs, index)
            if state.get('day') != day:
                state.update(day=day, first=opened, count=0, open=price_open, high=high, low=low)
            state['count'] += 1
            state['high'] = max(state['high'], high)
            state['low'] = min(state['low'], low)
            required = ceil(((session_close - session_open) // MINUTE) * parameters['minimumCoverage'])
            if (closed == session_close and state['count'] >= required
                    and state['first'] < session_open + parameters['openingToleranceMinutes'] * MINUTE):
                high, low = state['high'], state['low']
                values = (state['open'], high, low, price_close,
                          (price_close - low) / (high - low) if high > low else None)
        for field, value in zip(result, values):
            result[field].append(value)
    return result


def _prior_session_poc(context, inputs, parameters):
    state = context.replay_state if context.replay_state is not None else {}
    binning = PriceBinningSpec(Decimal(str(parameters['tickSize'])), 1)
    result = []
    for index, minute in enumerate(_minutes(context, state)):
        if minute is None:
            result.append(None)
            continue
        day, _, closed, session_open, session_close, previous_day = minute
        result.append(state.get('sealed_poc') if state.get('sealed_day') == previous_day else None)
        if state.get('day') != day:
            state.update(day=day, count=0, profile={}, volume=0.0, price_volume=0.0)
        opened, high, low, price_close = _ohlc(inputs, index)
        volume = inputs['volume'][index]
        if type(volume) not in (int, float) or not isfinite(volume) or volume < 0:
            raise ValueError('US cash-session POC requires finite nonnegative volume')
        contributions = contribution_for_bar({'open': opened, 'high': high, 'low': low,
                                              'close': price_close, 'volume': volume},
                                             binning, allocation_mode='uniform_range', row_index=index)
        profile = state['profile']
        for tick, quantity in contributions.items():
            if quantity:
                profile[tick] = profile.get(tick, 0.0) + quantity
        if len(profile) > 4096:
            raise ValueError('US cash-session profile exceeds 4096 active bins')
        state['count'] += 1
        state['volume'] += volume
        state['price_volume'] += (high + low + price_close) * volume
        if closed == session_close:
            complete = state['count'] == (session_close - session_open) // MINUTE
            poc = None
            if complete and profile:
                vwap = state['price_volume'] / (3 * state['volume'])
                max_volume = max(profile.values())
                candidates = [binning.bin_center(tick) for tick, weight in profile.items()
                              if max_volume - weight <= 1e-9]
                distance = min(abs(price - vwap) for price in candidates)
                poc = min(price for price in candidates if abs(price - vwap) - distance <= 1e-12)
            state.update(sealed_day=day, sealed_poc=poc)
    return {'poc': result}


SESSION_OHLC = CallableIndicatorKernel(IndicatorDefinition(
    name='us_cash_session_ohlc', version='1.0.0', title='US Cash Session OHLC and IBS',
    title_zh='美股正规时段 OHLC 与 IBS', category='price',
    description='NYSE calendar OHLC and IBS from 1m bars, published only on the confirmed closing minute.',
    description_zh='按 NYSE 日历聚合 1 分钟数据，仅在确认的收盘分钟输出 OHLC 与 IBS。',
    input_ports=OHLC,
    parameters=(ParameterDefinition('minimumCoverage', 'number', .9, exclusive_minimum=0, maximum=1),
                ParameterDefinition('openingToleranceMinutes', 'integer', 5, minimum=1, maximum=390)),
    output_ports=tuple(OutputPortDefinition(field, default_alias=f'session_{field}')
                       for field in ('open', 'high', 'low', 'close', 'ibs')),
), _session_ohlc, required_history=lambda _: HistoryRequirement.bars(390))

PRIOR_SESSION_POC = CallableIndicatorKernel(IndicatorDefinition(
    name='us_cash_prior_session_poc', version='1.0.0', title='Previous US Cash Session POC',
    title_zh='前一美股正规时段 POC', category='volume',
    description='Prior NYSE session POC from complete 1m bars, with uniform tick allocation and HLC3 VWAP tie-break.',
    description_zh='基于前一完整 NYSE 时段的 1 分钟数据均摊逐价位成交量，以 HLC3 VWAP 处理等量价位。',
    input_ports=(*OHLC, InputPortDefinition('volume', default_ref='bar.volume', allowed_refs=('bar.volume',))),
    parameters=(ParameterDefinition('tickSize', 'number', .25, exclusive_minimum=0),),
    output_ports=(OutputPortDefinition('poc', default_alias='prior_session_poc'),),
), _prior_session_poc, required_history=lambda _: HistoryRequirement.bars(1440))
