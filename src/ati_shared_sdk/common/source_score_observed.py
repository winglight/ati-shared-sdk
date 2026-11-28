"""Score-date observations from actual replay, never an exchange calendar.

Selection is bound before replay without looking at future/holdout bars. Actual
rows determine reporting dates only. This module never filters signals, changes
positions, fills, strategy sessions, or invents a missing-period denominator.
"""
from collections.abc import Mapping
from copy import deepcopy
from zoneinfo import ZoneInfo
from ati_shared_sdk.common.canonical_json import canonical_hash
from ati_shared_sdk.common.source_score_calendar import nonpositive_close_evidence
from ati_shared_sdk.common.source_scoring import SourceScoringContract, instant, finite
from ati_shared_sdk.common.source_execution_contract import SourceExecutionHistoryBinding


class ObservedSourceScoreCalendar:
    def __init__(self, contract, packet, *, expected_calendar_hash, history_binding):
        self.contract = SourceScoringContract.model_validate(contract)
        self.history = SourceExecutionHistoryBinding.model_validate(
            history_binding.model_dump() if hasattr(history_binding, 'model_dump') else history_binding)
        if not isinstance(packet, Mapping):
            raise ValueError('source_observed_calendar_packet_missing')
        self.packet = deepcopy(dict(packet)); self.hash = canonical_hash(self.packet)
        if (self.packet.get('schemaVersion') != 'source-score-calendar.v2'
                or self.packet.get('coverageBasis') != 'OBSERVED_TIMESTAMPS'
                or self.packet.get('observationStatus') != 'DEFERRED_TO_REPLAY'
                or self.hash != expected_calendar_hash
                or self.contract.historyBindingHash != self.history.binding_hash
                or self.contract.historyOrigin != self.history.historyOrigin
                or (self.contract.sourceCalendarHash is not None and self.contract.sourceCalendarHash != self.hash)):
            raise ValueError('source_observed_calendar_binding_mismatch')
        # No caller-supplied schedule or source-quality claim can masquerade as
        # observations. Old v1 packets retain their original validator/hash.
        if any(k in packet for k in ('sessions', 'coverage', 'expectedBars', 'coverageComplete')):
            raise ValueError('source_observed_calendar_requires_selection_only')
        key = packet.get('datasetKey')
        if not isinstance(key, str) or len(key.split('|')) != 2 or not all(key.split('|')):
            raise ValueError('source_observed_calendar_dataset_invalid')
        self.zone = ZoneInfo(packet['timezone'])
        self.lower = instant(packet['window']['startTime']); self.upper = instant(packet['window']['endTime'])
        if not (self.contract.authorizedReadStart <= self.lower <= self.contract.scoreStart < self.contract.scoreEndExclusive <= self.upper
                <= self.contract.authorizedReadEndExclusive):
            raise ValueError('source_calendar_outside_authorized_read')
        self.days = []
        self.last_open = self.last_close = self.last_equity = None
        self.score_boundary = None

    def observe(self, *, opened, closed, equity):
        opened, closed, equity = instant(opened), instant(closed), finite(equity)
        if (not self.history.historyOrigin <= opened < closed <= self.contract.scoreEndExclusive
                or (self.last_close is not None and opened < self.last_close)):
            raise ValueError('source_calendar_bar_clock')
        if self.score_boundary is None and opened >= self.contract.scoreStart:
            self.score_boundary = {'firstScoredOpen': opened.isoformat(),
                'previousClose': self.last_close.isoformat() if self.last_close is not None else None}
        label = opened.astimezone(self.zone).date().isoformat()
        if self.days and label < self.days[-1]['date']:
            raise ValueError('source_observed_day_order')
        if not self.days or label != self.days[-1]['date']:
            self.days.append({'date':label, 'firstOpen':opened.isoformat(), 'firstClose':closed.isoformat(),
                'lastOpen':opened.isoformat(), 'lastClose':closed.isoformat(), 'observedBarCount':0, 'equity':equity})
        row = self.days[-1]
        row.update(lastOpen=opened.isoformat(), lastClose=closed.isoformat(), equity=equity,
                   observedBarCount=row['observedBarCount'] + 1)
        self.last_open, self.last_close, self.last_equity = opened, closed, equity

    def assert_closed_gap(self, start, end):
        start, end = instant(start), instant(end)
        if (not self.lower <= start <= end <= min(self.upper, self.contract.scoreEndExclusive)
                or self.last_close is None or start != self.last_close):
            raise ValueError('source_observed_gap_not_at_replay_frontier')
        # Only the full ordered native replay can establish the next actual
        # bar. This is not a holiday/exchange-closed assertion.
        return {'calendarHash':self.hash, 'startTime':start.isoformat(), 'endTime':end.isoformat(),
                'noObservedBars':True, 'noTradingExpected':None, 'coverageComplete':None}

    def validate_score_baseline(self, observed):
        """Validate a historical baseline, not a gap at today's replay frontier."""
        observed = instant(observed)
        boundary = self.score_boundary
        if boundary is None:
            raise ValueError('source_observed_baseline_boundary_missing')
        first = instant(boundary['firstScoredOpen'])
        if first == self.contract.scoreStart and observed == first:
            return
        previous = boundary['previousClose']
        if (previous is None or observed != instant(previous)
                or not observed <= self.contract.scoreStart < first):
            raise ValueError('source_observed_baseline_boundary_mismatch')

    def validate_complete_replay(self):
        # The native read/owner chain proves which payloads were consumed.
        # There is deliberately no theoretical count to compare against.
        return None

    validate_replay_through_terminal_mark = validate_complete_replay

    def report(self):
        if self.last_close is None:
            raise ValueError('source_calendar_no_observations')
        observations, returns, partial = [], [], []
        previous = invalid_return_equity = None
        for row in self.days:
            opened, closed = instant(row['firstOpen']), instant(row['lastClose'])
            if closed < self.contract.scoreStart or opened >= self.contract.scoreEndExclusive:
                continue
            item = {'sessionId':row['date'], 'date':row['date'], 'closeTime':row['lastClose'],
                'equity':row['equity'], 'firstBarTime':row['firstOpen'], 'lastBarTime':row['lastOpen'],
                'observedBarCount':row['observedBarCount'], 'expectedBarCount':None,
                'complete':None, 'fullSessionInsideScore':None,
                'fullObservedRangeInsideScore':self.contract.scoreStart <= opened and closed <= self.contract.scoreEndExclusive}
            observations.append(item)
            invalid_return_equity = invalid_return_equity or nonpositive_close_evidence(previous, item)
            if previous is not None and instant(previous['closeTime']) >= self.contract.scoreStart:
                if invalid_return_equity is not None:
                    previous = item
                    continue
                returns.append({'sessionId':item['date'], 'date':item['date'],
                    'previousCloseTime':previous['closeTime'], 'closeTime':item['closeTime'],
                    'startEquity':previous['equity'], 'equity':item['equity'],
                    'pnl':item['equity']-previous['equity'], 'return':item['equity']/previous['equity']-1,
                    'complete':None, 'observationBasis':'CONSECUTIVE_OBSERVED_DAY_LAST_CLOSES'})
            else:
                partial.append({'sessionId':row['date'], 'reason':'NO_IN_WINDOW_PREVIOUS_OBSERVED_CLOSE'})
            previous = item
        return {'schemaVersion':'source-session-evidence.v2', 'sourceContractHash':self.contract.contract_hash,
            'calendarHash':self.hash, 'timezone':self.packet['timezone'], 'session':'OBSERVED_LOCAL_DAY',
            'scoreStart':self.contract.scoreStart.isoformat(), 'scoreEndExclusive':self.contract.scoreEndExclusive.isoformat(),
            'status':'OBSERVED', 'coverageBasis':'OBSERVED_TIMESTAMPS', 'coverageComplete':None,
            'missingSessions':None, 'sessionObservations':observations,
            'sessionReturnObservations':returns if invalid_return_equity is None else [], 'partialObservations':partial,
            **({'nonpositiveEquity': invalid_return_equity} if invalid_return_equity else {}),
            'lastObservedAt':self.last_close.isoformat(), 'lastEquity':self.last_equity,
            'completeCalendarIdentity':None, 'observationOnly':True, 'checkpoint':self.snapshot()}

    def snapshot(self):
        return deepcopy({'schemaVersion':'source-score-calendar-state.v2', 'sourceContractHash':self.contract.contract_hash,
            'calendarHash':self.hash, 'days':self.days, 'scoreBoundary':self.score_boundary,
            'lastOpen':self.last_open.isoformat() if self.last_open else None,
            'lastClose':self.last_close.isoformat() if self.last_close else None, 'lastEquity':self.last_equity})

    @classmethod
    def restore(cls, payload, contract, packet, **kwargs):
        result = cls(contract, packet, **kwargs)
        if (not isinstance(payload, dict) or set(payload) != set(result.snapshot())
                or payload['schemaVersion'] != 'source-score-calendar-state.v2'
                or payload['sourceContractHash'] != result.contract.contract_hash
                or payload['calendarHash'] != result.hash or not isinstance(payload['days'], list)):
            raise ValueError('source_calendar_checkpoint_identity')
        days = deepcopy(payload['days']); previous_close = None; previous_date = None
        keys = {'date','firstOpen','firstClose','lastOpen','lastClose','observedBarCount','equity'}
        for row in days:
            if not isinstance(row,dict) or set(row) != keys or type(row['observedBarCount']) is not int or row['observedBarCount'] <= 0:
                raise ValueError('source_calendar_checkpoint_counts')
            first, first_close, last, closed = map(instant, (row['firstOpen'],row['firstClose'],row['lastOpen'],row['lastClose']))
            if (not result.history.historyOrigin <= first < first_close <= closed <= result.contract.scoreEndExclusive
                    or not first <= last < closed
                    or (row['observedBarCount'] == 1 and (first != last or first_close != closed))
                    or (row['observedBarCount'] > 1 and first_close > last)
                    or first.astimezone(result.zone).date().isoformat() != row['date']
                    or last.astimezone(result.zone).date().isoformat() != row['date']
                    or (previous_close is not None and first < previous_close)
                    or (previous_date is not None and row['date'] <= previous_date)):
                raise ValueError('source_calendar_checkpoint_clock')
            finite(row['equity']); previous_close, previous_date = closed, row['date']
        if not days:
            if any(payload[k] is not None for k in ('lastOpen','lastClose','lastEquity')):
                raise ValueError('source_calendar_checkpoint_clock')
        elif (payload['lastOpen'] != days[-1]['lastOpen'] or payload['lastClose'] != days[-1]['lastClose']
              or finite(payload['lastEquity']) != days[-1]['equity']):
            raise ValueError('source_calendar_checkpoint_clock')
        boundary = deepcopy(payload['scoreBoundary'])
        if boundary is not None:
            if not isinstance(boundary, dict) or set(boundary) != {'firstScoredOpen','previousClose'}:
                raise ValueError('source_calendar_checkpoint_boundary')
            first = instant(boundary['firstScoredOpen'])
            previous = instant(boundary['previousClose']) if boundary['previousClose'] is not None else None
            if (not days or not result.contract.scoreStart <= first <= instant(payload['lastOpen'])
                    or not result.history.historyOrigin <= first < result.contract.scoreEndExclusive
                    or (previous is not None and not result.history.historyOrigin < previous <= first)
                    or (first > result.contract.scoreStart and (previous is None or previous > result.contract.scoreStart))):
                raise ValueError('source_calendar_checkpoint_boundary')
            matching = next((r for r in days if r['date'] == first.astimezone(result.zone).date().isoformat()), None)
            if matching is None or not instant(matching['firstOpen']) <= first <= instant(matching['lastOpen']):
                raise ValueError('source_calendar_checkpoint_boundary')
        elif days and instant(payload['lastOpen']) >= result.contract.scoreStart:
            raise ValueError('source_calendar_checkpoint_boundary')
        result.score_boundary = boundary
        result.days = days
        result.last_open = instant(payload['lastOpen']) if days else None
        result.last_close = instant(payload['lastClose']) if days else None
        result.last_equity = payload['lastEquity']
        return result
