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
VERSION_2026 = 'bbe73-nyse-full-sessions.2019-2026.v1'
SOURCE_2026 = 'https://ir.theice.com/press/news-details/2025/NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/default.aspx'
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
 2026:'01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25',
}
_EARLY = {2019:'07-03 11-29 12-24',2020:'11-27 12-24',2021:'11-26',
          2022:'11-25',2023:'07-03 11-24',2024:'07-03 11-29 12-24',2025:'07-03 11-28 12-24',
          2026:'11-27 12-24'}
ZONE = ZoneInfo('America/New_York')
OLD = "marketLocalDate >= '2025-01-01' and marketLocalDate <= '2025-12-31' and marketLocalWeekday <= 5 and marketLocalDate not in parameters.closedDates and marketLocalDate not in parameters.earlyDates"
NEW = 'marketLocalDate in parameters.fullSessionDates'
_OPEN_FULL_SESSION = "({predicate}) and marketBarStartTime == '09:30:00'"
_RESET_COVERAGE = (
    "coverageMissing or tracking or (({predicate}) and "
    "marketBarStartTime > '09:30:00' and marketBarStartTime <= '15:55:00')"
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _bounds(start_date, end_date, version):
    lower, upper = date.fromisoformat(start_date), date.fromisoformat(end_date)
    last_year = {VERSION: 2025, VERSION_2026: 2026}.get(version)
    if (last_year is None or str(lower) != start_date or str(upper) != end_date
            or not date(2019,5,6) <= lower <= upper <= date(last_year,12,31)):
        raise ValueError('bbe73_calendar_outside_verified_bounds')
    return lower, upper


def build_bbe73_calendar_snapshot(start_date='2019-05-06', end_date='2025-12-31', *, version=VERSION):
    """Bind inclusive local dates; never assert physical coverage or warmup.

    Schedule dates are public metadata. The DEV default retains its original digest.
    """
    lower, upper = _bounds(start_date, end_date, version)
    import exchange_calendars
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
    # Keep the local calendar date within the requested inclusive boundary.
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
    sources = (*SOURCES, SOURCE_2026) if version == VERSION_2026 else SOURCES
    value = {'schemaVersion':version,'calendar':'XNYS','timezone':str(ZONE),
             'startDate':start_date,'endDate':end_date,'warmupStartDate':str(prefix),
             'warmupScored':False,'minimumCompletePriorSessions':6,'sources':list(sources),
             'implementation':{'name':'exchange_calendars','version':exchange_calendars.__version__},
             'sessions':sessions,'fullSessionDates':[s['date'] for s in sessions if s['fullSession']],
             'coverageValidated':False,'warmupValidated':False,'executionReady':False}
    return {**value,'snapshotHash':digest(value)}


def patch_bbe73_calendar(workflow, snapshot):
    """Return a new definition only. Caller must owner/CAS-bind an immutable child.

    Regenerate evidence, reject all noncanonical snapshots, and replace only the
    three known calendar predicates. Never mutate a frozen source or dataset.
    """
    canonical = build_bbe73_calendar_snapshot(snapshot['startDate'], snapshot['endDate'], version=snapshot['schemaVersion'])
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
    by_id = _calendar_transitions(config, OLD)
    config['exports']['fullSessionKnown'] = NEW
    by_id['openFullSession']['when'] = _OPEN_FULL_SESSION.format(predicate=NEW)
    by_id['newDayReset']['set']['coverageMissing'] = _RESET_COVERAGE.format(predicate=NEW)
    config['parameters'] = {'fullSessionDates':canonical['fullSessionDates']}
    metadata = result.setdefault('metadata',{})
    metadata['calendarScope'] = f"{snapshot['startDate']}..{snapshot['endDate']} full NYSE sessions; unscored calendar prefix from {snapshot['warmupStartDate']}; out-of-scope is technical missing"
    metadata['calendarSources'] = canonical['sources']
    metadata['calendarBinding'] = canonical
    return result


def _calendar_transitions(config, predicate):
    machines = config.get('machines', [])
    if len(machines) != 1 or machines[0].get('id') != 'rth':
        raise ValueError('bbe73_calendar_source_shape_mismatch')
    transitions = machines[0]['transitions']
    by_id = {transition['id']: transition for transition in transitions}
    if (len(by_id) != len(transitions)
            or by_id.get('openFullSession', {}).get('when') != _OPEN_FULL_SESSION.format(predicate=predicate)
            or by_id.get('newDayReset', {}).get('set', {}).get('coverageMissing')
            != _RESET_COVERAGE.format(predicate=predicate)):
        raise ValueError('bbe73_calendar_source_predicate_mismatch')
    return by_id


def require_bbe73_calendar_coverage(config, binding, start, end):
    """Reject an out-of-calendar evaluation without inspecting market bars."""
    if config.get('marketClockContext') != {'version': 'bar_clock.v1', 'timezone': str(ZONE)}:
        return
    predicate = (config.get('exports') or {}).get('fullSessionKnown')
    if predicate == OLD:
        lower, upper = date(2025, 1, 1), date(2025, 12, 31)
    elif predicate == NEW:
        if not isinstance(binding, dict):
            raise ValueError('The frozen XNYS calendar binding is missing.')
        try:
            _calendar_transitions(config, NEW)
            lower, upper = _bounds(binding['startDate'], binding['endDate'], binding['schemaVersion'])
            canonical = build_bbe73_calendar_snapshot(binding['startDate'], binding['endDate'],
                                                       version=binding['schemaVersion'])
            recorded = {k: v for k, v in binding.items() if k != 'snapshotHash'}
            comparable = {**recorded, 'implementation': canonical['implementation']}
            if (binding.get('snapshotHash') != digest(recorded)
                    or digest(comparable) != canonical['snapshotHash']
                    or (config.get('parameters') or {}).get('fullSessionDates') != canonical['fullSessionDates']):
                raise ValueError('calendar binding mismatch')
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError('The frozen XNYS calendar binding could not be verified.') from error
    else:
        return
    first = start.astimezone(ZONE).date()
    last = end.astimezone(ZONE).date()
    for day in (first + timedelta(days=offset) for offset in range((last-first).days + 1)):
        if lower <= day <= upper or day.weekday() >= 5:
            continue
        non_full = (_CLOSED.get(day.year, '') + ' ' + _EARLY.get(day.year, '')).split()
        if (day.strftime('%m-%d') not in non_full
                and start < datetime.combine(day, time(16), ZONE)
                and end > datetime.combine(day, time(9, 30), ZONE)):
            raise ValueError(
                f'The frozen XNYS calendar covers {lower} through {upper}. '
                f'The requested window {first} through {last} includes an uncovered session on {day} (New York time).'
            )
