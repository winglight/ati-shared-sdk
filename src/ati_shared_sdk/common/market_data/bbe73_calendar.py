"""Bounded, immutable BBE73 calendar binding. No prices, runs or plan writes.

Official NYSE notices establish dates; exchange_calendars is the implementation
cross-check, not the official source. Full sessions alone retain the original
BBE73 semantics (early closes do not enter its full-day TR/gap history).
"""
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
from zoneinfo import ZoneInfo

from .session_profiles import exact_session_profile, exact_session_schedule

VERSION = 'bbe73-nyse-full-sessions.2019-2025.v1'
SOURCES = (
 'https://ir.theice.com/press/news-details/2018/NYSE-Group-Announces-2019-2020-and-2021-Holiday-and-Early-Closings-Calendar/default.aspx',
 'https://ir.theice.com/press/news-details/2021/NYSE-Group-Announces-2022-2023-and-2024-Holiday-and-Early-Closings-Calendar/default.aspx',
 'https://ir.theice.com/press/news-details/2022/NYSE-Group-Announces-2023-2024-and-2025-Holiday-and-Early-Closings-Calendar/default.aspx',
 'https://ir.theice.com/press/news-details/2024/The-New-York-Stock-Exchange-Will-Close-Markets-on-January-9-to-Honor-the-Passing-of-Former-President-Jimmy-Carter-on-National-Day-of-Mourning/default.aspx',
)
_CLOSED = {
 2019:'01-01 01-21 02-18 04-19 05-27 07-04 09-02 11-28 12-25',
 2020:'01-01 01-20 02-17 04-10 05-25 07-03 09-07 11-26 12-25',
 2021:'01-01 01-18 02-15 04-02 05-31 07-05 09-06 11-25 12-24',
 2022:'01-17 02-21 04-15 05-30 06-20 07-04 09-05 11-24 12-26',
 2023:'01-02 01-16 02-20 04-07 05-29 06-19 07-04 09-04 11-23 12-25',
 2024:'01-01 01-15 02-19 03-29 05-27 06-19 07-04 09-02 11-28 12-25',
 2025:'01-01 01-09 01-20 02-17 04-18 05-26 06-19 07-04 09-01 11-27 12-25',
}
_EARLY = {2019:'07-03 11-29 12-24',2020:'11-27 12-24',2021:'11-26',
          2022:'11-25',2023:'07-03 11-24',2024:'07-03 11-29 12-24',2025:'07-03 11-28 12-24'}
ZONE = ZoneInfo('America/New_York')
OLD = "marketLocalDate >= '2025-01-01' and marketLocalDate <= '2025-12-31' and marketLocalWeekday <= 5 and marketLocalDate not in parameters.closedDates and marketLocalDate not in parameters.earlyDates"
NEW = 'marketLocalDate in parameters.fullSessionDates'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _bounds(start_date, end_date):
    lower, upper = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if str(lower) != start_date or str(upper) != end_date or not date(2019,5,6) <= lower <= upper <= date(2025,12,31):
        raise ValueError('bbe73_calendar_outside_verified_development_bounds')
    return lower, upper


def build_bbe73_calendar_snapshot(start_date='2019-05-06', end_date='2025-12-31'):
    """Bind inclusive local dates; never assert physical coverage or warmup.

    No 2026 data is read. Schedule dates are public metadata, not price data.
    """
    import exchange_calendars
    lower, upper = _bounds(start_date, end_date)
    # Calendar prefix is explicit and unscored. Physical source readiness remains
    # a separate gate; never consume the first six scoring days as warmup.
    prefix = lower
    completed = 0
    while completed < 6:
        prefix -= timedelta(days=1)
        if prefix < date(2019,1,1):
            raise ValueError('bbe73_calendar_warmup_outside_verified_bounds')
        token = prefix.strftime('%m-%d')
        if prefix.weekday() < 5 and token not in (_CLOSED[prefix.year]+' '+_EARLY[prefix.year]).split():
            completed += 1
    start = datetime.combine(prefix, time(), ZONE).astimezone(UTC)
    end = datetime.combine(upper + timedelta(days=1), time(), ZONE).astimezone(UTC)
    # Keep the requested calendar year below 2026 even at the exclusive boundary.
    schedule = exact_session_schedule(exact_session_profile('US_EQUITIES','RTH','etf.SPY','5m'),
                                      'etf.SPY', start, end - timedelta(microseconds=1))
    actual = {row['date']: row for row in schedule['sessions'] if str(prefix) <= row['date'] <= end_date}
    expected = {}
    day = prefix
    while day <= upper:
        token = day.strftime('%m-%d')
        if day.weekday() < 5 and token not in _CLOSED[day.year].split():
            close_hour = 13 if token in _EARLY[day.year].split() else 16
            expected[str(day)] = (datetime.combine(day,time(9,30),ZONE).astimezone(UTC),
                                  datetime.combine(day,time(close_hour),ZONE).astimezone(UTC))
        day += timedelta(days=1)
    if set(actual) != set(expected) or any((actual[d]['sessionOpen'],actual[d]['sessionClose']) != times for d,times in expected.items()):
        raise ValueError('bbe73_calendar_official_schedule_mismatch')
    sessions = [{'date':d,'sessionOpen':opened.isoformat(),'sessionClose':closed.isoformat(),
                 'fullSession':closed-opened == timedelta(hours=6,minutes=30)}
                for d,(opened,closed) in sorted(expected.items())]
    value = {'schemaVersion':VERSION,'calendar':'XNYS','timezone':str(ZONE),
             'startDate':start_date,'endDate':end_date,'warmupStartDate':str(prefix),
             'warmupScored':False,'minimumCompletePriorSessions':6,'sources':list(SOURCES),
             'implementation':{'name':'exchange_calendars','version':exchange_calendars.__version__},
             'sessions':sessions,'fullSessionDates':[s['date'] for s in sessions if s['fullSession']],
             'coverageValidated':False,'warmupValidated':False,'executionReady':False}
    return {**value,'snapshotHash':digest(value)}


def patch_bbe73_calendar(workflow, snapshot):
    """Return a new definition only. Caller must owner/CAS-bind an immutable child.

    Regenerate evidence, reject all noncanonical snapshots, and replace only the
    three known calendar predicates. Never mutate a frozen source or dataset.
    """
    canonical = build_bbe73_calendar_snapshot(snapshot['startDate'],snapshot['endDate'])
    if snapshot != canonical:
        raise ValueError('bbe73_calendar_snapshot_mismatch')
    result = deepcopy(workflow)
    nodes = [n for n in result.get('nodes',[]) if n.get('nodeId') == 'rth']
    if len(nodes) != 1 or nodes[0].get('type') != 'feature.state_machine':
        raise ValueError('bbe73_calendar_source_shape_mismatch')
    config = nodes[0]['config']
    if config.get('marketClockContext') != {'version':'bar_clock.v1','timezone':str(ZONE)}:
        raise ValueError('bbe73_calendar_source_clock_mismatch')
    if config.get('parameters') != {'closedDates':['2025-'+s for s in _CLOSED[2025].split()],
                                    'earlyDates':['2025-'+s for s in _EARLY[2025].split()]}:
        raise ValueError('bbe73_calendar_source_parameters_mismatch')
    if config['exports'].get('fullSessionKnown') != OLD:
        raise ValueError('bbe73_calendar_source_predicate_mismatch')
    machines = config.get('machines',[])
    if len(machines) != 1 or machines[0].get('id') != 'rth':
        raise ValueError('bbe73_calendar_source_shape_mismatch')
    transitions = machines[0]['transitions']
    by_id = {t['id']:t for t in transitions}
    opening = '('+OLD+") and marketBarStartTime == '09:30:00'"
    reset = 'coverageMissing or tracking or (('+OLD+") and marketBarStartTime > '09:30:00' and marketBarStartTime <= '15:55:00')"
    if len(by_id) != len(transitions) or by_id.get('openFullSession',{}).get('when') != opening or by_id.get('newDayReset',{}).get('set',{}).get('coverageMissing') != reset:
        raise ValueError('bbe73_calendar_source_predicate_mismatch')
    config['exports']['fullSessionKnown'] = NEW
    by_id['openFullSession']['when'] = opening.replace(OLD,NEW)
    by_id['newDayReset']['set']['coverageMissing'] = reset.replace(OLD,NEW)
    config['parameters'] = {'fullSessionDates':canonical['fullSessionDates']}
    metadata = result.setdefault('metadata',{})
    metadata['calendarScope'] = f"{snapshot['startDate']}..{snapshot['endDate']} full NYSE sessions; unscored calendar prefix from {snapshot['warmupStartDate']}; out-of-scope is technical missing"
    metadata['calendarSources'] = list(SOURCES)
    metadata['calendarBinding'] = canonical
    return result
