"""Actual research observations. Absence of a bar is not a calendar violation.

This describes bytes read, not a completeness certificate. It never derives an
expected denominator, venue identity, holiday grid or future completion clock.
"""
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, time, timezone

from .equity_calendar import (
    EQUITY_23X5_START, EQUITY_ETH_CALENDAR_VERSION, EQUITY_ETH_PROFILES, NEW_YORK, equity_trade_date,
)

BASIS = 'OBSERVED_TIMESTAMPS'
SCHEMA = 'research-observed-coverage.v1'


def instant(value):
    result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError('observed coverage requires timezone-aware timestamps')
    return result.astimezone(timezone.utc)


def text(value):
    return instant(value).isoformat().replace('+00:00', 'Z')


def is_observed(row):
    return isinstance(row, Mapping) and row.get('coverageBasis') == BASIS


def normalize(row, *, start, end):
    """Validate actual scope, or preserve an old annotation as unknown.

    Legacy calendar evidence is not a fresh physical read. In particular a phase
    clip cannot recalculate observed bars from its theoretical missing ranges.
    """
    if not isinstance(row, Mapping):
        raise ValueError('research coverage row must be a mapping')
    lower, upper = instant(start), instant(end)
    if lower >= upper:
        raise ValueError('observed coverage window is empty')
    key = row.get('datasetKey')
    if not isinstance(key, str) or len(key.split('|')) != 2 or not all(key.split('|')):
        raise ValueError('observed coverage dataset key is invalid')
    symbol, timeframe = key.split('|')
    if row.get('symbol', symbol) != symbol or row.get('timeframe', timeframe) != timeframe:
        raise ValueError('observed coverage dataset labels disagree')
    window = row.get('window')
    if not isinstance(window, Mapping):
        raise ValueError('observed coverage source window is missing')
    old_start, old_end = instant(window.get('startTime')), instant(window.get('endTime'))
    if not old_start <= lower < upper <= old_end:
        raise ValueError('observed coverage phase leaves the original source window')
    result = deepcopy(dict(row))
    result.update(schemaVersion=SCHEMA, datasetKey=key, symbol=symbol, timeframe=timeframe,
        coverageBasis=BASIS, window={'startTime':text(lower), 'endTime':text(upper)},
        expectedBars=None, missingBars=None, missingRatio=None, coverageComplete=None)
    if not is_observed(row) or (lower, upper) != (old_start, old_end):
        # Retain legacy records at their source, not as current causal proof.
        for field in ('sessions', 'missingBarRanges', 'contextProof', 'firstBarTime',
                      'lastBarTime', 'firstAvailableAt', 'observedBars', 'equityEthObservation'):
            result.pop(field, None)
        result.update(observedBars=None, observationStatus='UNKNOWN')
        if is_observed(row) and isinstance(row.get('contextProof'), Mapping):
            result['contextProof'] = deepcopy(row['contextProof'])
            observations = row['contextProof'].get('observations')
            if isinstance(observations, list):
                selected = [item for item in observations if lower <= instant(item['timestamp']) < upper]
                result.update(observedBars=len(selected), observationStatus='OBSERVED',
                    firstBarTime=selected[0]['timestamp'] if selected else None,
                    lastBarTime=selected[-1]['timestamp'] if selected else None)

    else:
        count = row.get('observedBars')
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError('observed count must be nonnegative or unknown')
        if count:
            first, last = instant(row.get('firstBarTime')), instant(row.get('lastBarTime'))
            if not lower <= first <= last < upper:
                raise ValueError('observed labels leave their read window')
        if count == 0 and (row.get('firstBarTime') is not None or row.get('lastBarTime') is not None):
            raise ValueError('empty observation cannot contain labels')
        result['observationStatus'] = 'UNKNOWN' if count is None else 'OBSERVED'
    return result


class ObservedCoverageAccumulator:
    def __init__(self, *, symbol, timeframe, start, end, role=None, calendar=None):
        self.start, self.end = instant(start), instant(end)
        self.row = dict(schemaVersion=SCHEMA, coverageBasis=BASIS,
            datasetKey=f'{symbol}|{timeframe}', symbol=symbol, timeframe=timeframe,
            window={'startTime':text(start), 'endTime':text(end)},
            observedBars=0, firstBarTime=None, lastBarTime=None,
            expectedBars=None, missingBars=None, missingRatio=None, coverageComplete=None,
            observationStatus='OBSERVED')
        if role is not None:
            self.row['coverageRole'] = role
        self.previous = None
        self.context = [] if role == 'HIGHER_CONTEXT' else None
        self.equity_profile = EQUITY_ETH_PROFILES.get(calendar)
        if self.equity_profile is not None:
            self.row['equityEthObservation'] = {
                'sessionProfile': self.equity_profile, 'calendarVersion': EQUITY_ETH_CALENDAR_VERSION,
                'scheduledStart': text(EQUITY_23X5_START), 'preLaunchBars': 0, 'postLaunchBars': 0,
                'observedOvernightBars': 0, 'firstObservedOvernightBar': None,
            }

    def add_timestamps(self, values):
        for value in values:
            stamp = instant(value)
            if not self.start <= stamp < self.end or (self.previous is not None and stamp <= self.previous):
                raise ValueError('observed labels are outside scope, duplicate or unordered')
            self.previous = stamp
            self.row['observedBars'] += 1
            self.row['firstBarTime'] = self.row['firstBarTime'] or text(stamp)
            self.row['lastBarTime'] = text(stamp)
            if self.equity_profile is not None:
                equity = self.row['equityEthObservation']
                if stamp < EQUITY_23X5_START:
                    equity['preLaunchBars'] += 1
                else:
                    equity['postLaunchBars'] += 1
                    local_time = stamp.astimezone(NEW_YORK).time()
                    if (local_time >= time(21) or local_time < time(4)) and equity_trade_date(stamp, self.equity_profile):
                        equity['observedOvernightBars'] += 1
                        if equity['firstObservedOvernightBar'] is None:
                            equity['firstObservedOvernightBar'] = text(stamp)

    def add_timing_rows(self, rows):
        for row in rows:
            stamp = instant(row.get('timestamp'))
            self.add_timestamps([stamp])
            clocks = [instant(row[f]) for f in ('end', 'aggregationBoundary', 'availableAt', 'available_at') if row.get(f) is not None]
            if not clocks or any(clock <= stamp for clock in clocks):
                raise ValueError('observed completion clock is missing or precedes its label')
            if any(row.get(f) is False for f in ('is_closed', 'isClosed', 'closed')):
                raise ValueError('observed context contains an unfinished bar')
            # Explicit null publication/revision means unknown, not the end
            # clock. Unknown history must not be promoted to already available.
            publication = ('availableAt', 'available_at', 'revisionAvailableAt', 'revision_available_at')
            unknown = any(field in row and row[field] is None for field in publication)
            revisions = [instant(row[field]) for field in publication if row.get(field) is not None]
            available = None if unknown else max([*clocks, *revisions])
            rendered = text(available) if available is not None else None
            self.row.setdefault('firstAvailableAt', rendered)
            if self.context is not None:
                self.context.append({'timestamp':text(stamp), 'availableAt':rendered})

    def finalize(self):
        row = deepcopy(self.row)
        if self.context is not None:
            row['contextProof'] = {'schemaVersion':SCHEMA, 'readWindow':deepcopy(row['window']),
                                   'observations':deepcopy(self.context)}
        return row


def prefix_count(evidence, *, as_of, lower_bound=None):
    proof = evidence.get('contextProof')
    if not isinstance(proof, Mapping) or proof.get('schemaVersion') != SCHEMA:
        raise ValueError('actual context timing must be refreshed before counting history')
    bounds = proof.get('readWindow') or {}
    lower, upper = instant(bounds.get('startTime')), instant(bounds.get('endTime'))
    cutoff = instant(as_of)
    floor = lower if lower_bound is None else instant(lower_bound)
    if not lower <= floor <= cutoff <= upper:
        raise ValueError('actual context evaluation leaves its read window')
    rows = proof.get('observations')
    if not isinstance(rows, list):
        raise ValueError('actual context observations are missing')
    count, previous, prefix_available, blocked = 0, None, lower, False
    for row in rows:
        stamp = instant(row.get('timestamp'))
        available = instant(row['availableAt']) if row.get('availableAt') is not None else None
        if not lower <= stamp < upper or (available is not None and available <= stamp) or (previous is not None and stamp <= previous):
            raise ValueError('actual context timing is invalid')
        previous = stamp
        blocked = blocked or available is None
        if available is not None:
            prefix_available = max(prefix_available, available)
        if not blocked and stamp >= floor and prefix_available <= cutoff:
            count += 1
    return count
