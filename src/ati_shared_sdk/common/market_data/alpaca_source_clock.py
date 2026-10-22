"""Narrow historical source clock, not a trading/Risk session or bar filter.

Official Alpaca 2022-02-23 announcement: extended hours effective 2022-02-24,
04:00-20:00 ET, half-days 04:00-17:00. BOATS/overnight is a separate feed.
This contract deliberately stops at the end of 2022, not the later SIP rollout.
"""
from datetime import datetime, time
from importlib.metadata import version
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule

PROFILE = 'alpaca-sip-us-equity-extended-2022.v1'
EVIDENCE = (
    'https://alpaca.markets/blog/alpaca-introduces-stock-trading-from-4-am-to-8-pm-et/',
    'https://docs.alpaca.markets/us/docs/245-trading',
)


def required_source_sessions(source, start, end, read_start):
    attrs = source.get('attributes') or {}
    zone = ZoneInfo('America/New_York')
    lower = datetime(2022, 2, 24, tzinfo=zone)
    upper = datetime(2023, 1, 1, tzinfo=zone)
    if (attrs.get('provider') != 'alpaca' or attrs.get('feed') != 'sip'
            or attrs.get('rawOnly') is not True or attrs.get('priceAdjustment') != 'none'
            or attrs.get('timestampConvention') != 'bar_start' or attrs.get('timezone') != 'UTC'
            or attrs.get('calendar') != 'US_EQUITIES'
            or source.get('assetClass') not in {'stock', 'etf'}
            or source.get('timeframe') not in {'1m', '5m', '15m', '30m'}
            or not lower <= read_start <= start < end <= upper):
        raise ValueError('registered_empty_tail_unsupported_source_clock')
    profile = exact_session_profile('US_EQUITIES', 'RTH', source['instrumentId'], source['timeframe'])
    rows = exact_session_schedule(profile, source['instrumentId'], start, end)['sessions']
    sessions = []
    for row in rows:
        opened = row['sessionOpen'].astimezone(zone)
        closed = row['sessionClose'].astimezone(zone)
        if opened.date() < start.astimezone(zone).date() or opened.date() > end.astimezone(zone).date():
            continue
        if opened.time() != time(9, 30) or closed.time() not in {time(13), time(16)}:
            raise ValueError('registered_empty_tail_unsupported_source_clock')
        first = datetime.combine(opened.date(), time(4), zone)
        last = datetime.combine(opened.date(), time(17 if closed.hour == 13 else 20), zone)
        if first < end and last > start:
            sessions.append({'date': row['date'], 'sessionOpen': first, 'sessionClose': last})
    return sessions, {'profile': PROFILE, 'sources': list(EVIDENCE),
                      'calendarVersion': 'exchange_calendars:' + version('exchange_calendars')}
