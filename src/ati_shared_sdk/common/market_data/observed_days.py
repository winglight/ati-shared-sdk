"""O(observed days) planning projection; no exchange calendars or fake slots."""
from zoneinfo import ZoneInfo
from .observed_coverage import instant, text


class ObservedDayProjection:
    def __init__(self, *, start, end, timezone_name='UTC'):
        self.lower, self.upper = instant(start), instant(end)
        self.zone = ZoneInfo(timezone_name)
        self.days = {}
        self.previous = None
        self.unknown = 0

    def add_timing_rows(self, rows):
        for row in rows:
            stamp = instant(row.get('timestamp'))
            if not self.lower <= stamp < self.upper or (self.previous is not None and stamp <= self.previous):
                raise ValueError('observed day labels leave scope or are unordered')
            self.previous = stamp
            closed_values = [instant(row[k]) for k in ('end','aggregationBoundary') if row.get(k) is not None]
            clock_fields = ('availableAt','available_at','revisionAvailableAt','revision_available_at')
            unknown = any(k in row and row[k] is None for k in clock_fields)
            if not closed_values or unknown or any(row.get(k) is False for k in ('is_closed','isClosed','closed')):
                self.unknown += 1
                continue
            closed = max(closed_values)
            if closed <= stamp:
                raise ValueError('observed day close must follow its actual label')
            available = max([closed, *[instant(row[k]) for k in clock_fields if row.get(k) is not None]])
            if closed > self.upper or available > self.upper:
                self.unknown += 1
                continue
            label = stamp.astimezone(self.zone).date().isoformat()
            if label not in self.days:
                self.days[label] = {'date':label, 'startTime':text(stamp), 'firstBarTime':text(stamp),
                    'sessionOpen':text(stamp), 'observedBars':0, 'coverageBasis':'OBSERVED_TIMESTAMPS',
                    'sessionBasis':'OBSERVED_LOCAL_DAY', 'coverageComplete':None}
            day = self.days[label]
            day.update(endTime=text(closed), lastBarEnd=text(closed), sessionClose=text(closed),
                lastBarTime=text(stamp), observedBars=day['observedBars']+1)

    def finalize(self):
        return [dict(row) for row in self.days.values()]
