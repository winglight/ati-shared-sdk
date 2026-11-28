"""Versioned source scoring observations, never an executable bar filter.

V2 binds only an authorized selection and observes actual native replay dates.
V1 preserves the exact historical session validator for old frozen packets.
Hashes prove integrity, not authorization. See docs/source-score-calendar.md.
"""
from copy import deepcopy
from datetime import timedelta
from math import isclose
from ati_shared_sdk.common.canonical_json import canonical_hash
from ati_shared_sdk.common.source_scoring import SourceScoringContract, instant, finite
from ati_shared_sdk.common.source_execution_contract import SourceExecutionHistoryBinding
from ati_shared_sdk.common.market_data.research_coverage import slice_bar_coverage
from ati_shared_sdk.common.market_data.session_grid import session_bar_grid, canonical_matching_intervals
from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile
from ati_shared_sdk.common.workflow_timeframes import workflow_timeframe_seconds

_FIELDS=('date','startTime','endTime','sessionOpen','sessionClose','matchingIntervals')

def calendar_hash(packet):
    return canonical_hash(packet)


def nonpositive_close_evidence(previous, current):
    if current['equity'] > 0:
        return None
    return {'sessionId': current['sessionId'], 'date': current['date'], 'closeTime': current['closeTime'],
            'equity': current['equity'], 'previousCloseTime': previous['closeTime'] if previous else None,
            'startEquity': previous['equity'] if previous else None}


def _session(row):
    result={k:deepcopy(row[k]) for k in _FIELDS if k in row}
    for key in ('startTime','endTime','sessionOpen','sessionClose'):
        if key in result:result[key]=instant(result[key]).isoformat()
    if 'matchingIntervals' in result:
        result['matchingIntervals']=[{k:instant(v).isoformat() for k,v in part.items()} for part in result['matchingIntervals']]
    return result


class SourceScoreCalendar:
    def __new__(cls, contract, packet, **kwargs):
        if isinstance(packet, dict) and packet.get('schemaVersion') == 'source-score-calendar.v2':
            from ati_shared_sdk.common.source_score_observed import ObservedSourceScoreCalendar
            return ObservedSourceScoreCalendar(contract, packet, **kwargs)
        return super().__new__(cls)

    def __init__(self, contract, packet, *, expected_calendar_hash, history_binding):
        self.contract=SourceScoringContract.model_validate(contract)
        self.history=SourceExecutionHistoryBinding.model_validate(history_binding.model_dump() if hasattr(history_binding,'model_dump') else history_binding)
        self.packet=deepcopy(packet)
        self.hash=calendar_hash(self.packet)
        if (self.hash!=expected_calendar_hash or len(str(expected_calendar_hash))!=64
                or self.contract.historyBindingHash!=self.history.binding_hash
                or self.packet.get('schemaVersion')!='source-score-calendar.v1'):
            raise ValueError('source_calendar_binding_mismatch')
        bound=getattr(self.contract,'sourceCalendarHash',None)
        if bound is not None and bound!=self.hash:
            raise ValueError('source_calendar_scoring_binding_mismatch')
        key=self.packet.get('datasetKey'); identity=self.packet.get('sourceIdentity') or {}
        if (not isinstance(key,str) or '|' not in key
                or identity.get('sourceDatasetVersions',{}).get(key)!=self.history.historySourceVersionId
                or identity.get('sourceManifestHashes',{}).get(key)!=self.history.sourceManifestHash):
            raise ValueError('source_calendar_history_identity')
        self.lower=instant(self.packet['window']['startTime']);self.upper=instant(self.packet['window']['endTime'])
        if not (self.contract.authorizedReadStart<=self.lower<=self.contract.scoreStart<self.contract.scoreEndExclusive<=self.upper
                <=self.contract.authorizedReadEndExclusive):
            raise ValueError('source_calendar_outside_authorized_read')
        coverage=self.packet.get('coverage')
        if not isinstance(coverage,list) or len(coverage)!=1 or coverage[0].get('datasetKey')!=key:
            raise ValueError('source_calendar_coverage_missing')
        proof=coverage[0]
        if (proof.get('datasetVersion')!=self.history.historySourceVersionId
                or proof.get('manifestHash')!=self.history.sourceManifestHash
                or proof.get('session')!='ETH' or self.packet.get('session')!='ETH'):
            raise ValueError('source_calendar_coverage_identity')
        profile=exact_session_profile(proof.get('calendar'),proof.get('session'),proof.get('instrumentId'),proof.get('timeframe'))
        if self.packet.get('timezone')!=profile.timezone or proof.get('timezone')!=profile.timezone:
            raise ValueError('source_calendar_timezone_mismatch')
        # Also verifies audited schedule, session completeness, pauses and source
        # counts; a caller-supplied list cannot turn missing data into a holiday.
        checked=slice_bar_coverage(proof,start=self.lower,end=self.upper)
        if instant(proof['window']['startTime'])!=self.lower or instant(proof['window']['endTime'])!=self.upper:
            raise ValueError('source_calendar_coverage_window')
        sessions=self.packet.get('sessions')
        if (not isinstance(sessions,list) or not 0<len(sessions)<=10000
                or [_session(r) for r in sessions]!=[_session(r) for r in checked['sessions']]):
            raise ValueError('source_calendar_sessions_changed')
        seconds=workflow_timeframe_seconds(proof['timeframe'])
        if not seconds or seconds>=86400 or key.split('|')[1]!=proof['timeframe']:
            raise ValueError('source_calendar_intraday_timeframe_required')
        self.step=timedelta(seconds=seconds)
        self.rows=[_session(r) for r in sessions]
        self.grids=[session_bar_grid(r,self.step,start=max(self.lower,self.history.historyOrigin),end=min(self.upper,self.contract.scoreEndExclusive)) for r in self.rows]
        self.seen=[0]*len(self.rows)
        self.indices=[-1]*len(self.rows)
        self.missing=[False]*len(self.rows)
        self.closes=[None]*len(self.rows)
        self.cursor=0
        self.last_open=None;self.last_close=None;self.last_equity=None

    def assert_closed_gap(self,start,end):
        start,end=instant(start),instant(end)
        if not self.lower<=start<=end<=min(self.upper,self.contract.scoreEndExclusive):
            raise ValueError('source_calendar_gap_outside_coverage')
        if any(a<end and b>start for row in self.rows for a,b in canonical_matching_intervals(row)):
            raise ValueError('source_calendar_gap_contains_trading')
        return {'calendarHash':self.hash,'startTime':start.isoformat(),'endTime':end.isoformat(),'noTradingExpected':True}

    def observe(self,*,opened,closed,equity):
        opened,closed=instant(opened),instant(closed);equity=finite(equity)
        if (not self.history.historyOrigin<=opened<closed<=self.contract.scoreEndExclusive
                or closed-opened!=self.step or self.last_close is not None and opened<self.last_close):
            raise ValueError('source_calendar_bar_clock')
        # Advance only past certified closes, retaining whether they were really observed.
        while self.cursor<len(self.rows) and opened>=instant(self.rows[self.cursor]['sessionClose']):
            self.cursor+=1
        if self.cursor>=len(self.rows):
            raise ValueError('source_calendar_bar_outside_schedule')
        row=self.rows[self.cursor];grid=self.grids[self.cursor]
        index=grid.index_of(opened)
        if index is None:
            raise ValueError('source_calendar_unexpected_trading_bar')
        if index<=self.indices[self.cursor]:raise ValueError('source_calendar_repeated_bar')
        if index!=self.indices[self.cursor]+1:self.missing[self.cursor]=True
        self.indices[self.cursor]=index;self.seen[self.cursor]+=1
        if closed>instant(row['sessionClose']):raise ValueError('source_calendar_bar_crosses_close')
        if closed==instant(row['sessionClose']):
            self.closes[self.cursor]={'sessionId':row['date'],'date':row['date'],'closeTime':closed.isoformat(),'equity':equity}
        self.last_open=opened;self.last_close=closed;self.last_equity=equity

    def validate_complete_replay(self):
        # Prefix bars drive the carried position and recursive Pine indicators.
        # Missing pre-score data is not a harmless metric-only omission.
        for i,grid in enumerate(self.grids):
            if self.missing[i] or self.seen[i]!=grid.count or self.indices[i]!=grid.count-1:
                raise ValueError('source_calendar_prefix_or_score_history_missing')

    def validate_replay_through_terminal_mark(self):
        for index, grid in enumerate(self.grids[:self.cursor + 1]):
            expected = grid.count if index < self.cursor else self.indices[index] + 1
            if self.missing[index] or self.seen[index] != expected or self.indices[index] != expected - 1:
                raise ValueError('source_calendar_prefix_or_score_history_missing')

    def report(self):
        if self.last_close is None:raise ValueError('source_calendar_no_observations')
        self.validate_complete_replay()
        if self.last_close<self.contract.scoreEndExclusive:
            self.assert_closed_gap(self.last_close,self.contract.scoreEndExclusive)
        observations=[];partial=[];returns=[];previous=None;missing=[];invalid_return_equity=None
        for i,row in enumerate(self.rows):
            opened,closed=instant(row['sessionOpen']),instant(row['sessionClose'])
            if closed<self.contract.scoreStart or opened>=self.contract.scoreEndExclusive:continue
            actual=self.closes[i]
            full=(self.contract.scoreStart<=opened and closed<=self.contract.scoreEndExclusive)
            complete=bool(actual and not self.missing[i] and self.seen[i]==self.grids[i].count)
            if closed<=self.contract.scoreEndExclusive and (actual is None or not complete):
                missing.append(row['date'])
            if actual is not None:
                item={**actual,'observedBarCount':self.seen[i],'expectedBarCount':self.grids[i].count,'complete':complete,'fullSessionInsideScore':full}
                observations.append(item)
                invalid_return_equity = invalid_return_equity or nonpositive_close_evidence(previous, item)
                if previous is not None and complete and previous['complete'] and self.contract.scoreStart<=instant(previous['closeTime']):
                    start_equity=previous['equity']
                    if invalid_return_equity is None:
                        returns.append({'sessionId':item['sessionId'],'date':item['date'],'previousCloseTime':previous['closeTime'],
                            'closeTime':item['closeTime'],'startEquity':start_equity,'equity':item['equity'],
                            'pnl':item['equity']-start_equity,'return':item['equity']/start_equity-1,'complete':True})
                else:partial.append({'sessionId':row['date'],'reason':'NO_COMPLETE_IN_WINDOW_PREVIOUS_CLOSE' if complete else 'INCOMPLETE_ACTUAL_SESSION'})
                previous=item
            else:
                previous=None
                partial.append({'sessionId':row['date'],'reason':'PARTIAL_END' if closed>self.contract.scoreEndExclusive else 'ACTUAL_CLOSE_MISSING'})
        return {'schemaVersion':'source-session-evidence.v1','sourceContractHash':self.contract.contract_hash,
            'calendarHash':self.hash,'timezone':self.packet['timezone'],'session':'ETH',
            'scoreStart':self.contract.scoreStart.isoformat(),'scoreEndExclusive':self.contract.scoreEndExclusive.isoformat(),
            'status':'COMPLETE' if not missing else 'INCOMPLETE','missingSessions':missing,
            'sessionObservations':observations,'sessionReturnObservations':returns if invalid_return_equity is None else [],
            **({'nonpositiveEquity': invalid_return_equity} if invalid_return_equity else {}),'partialObservations':partial,
            'lastObservedAt':self.last_close.isoformat(),'lastEquity':self.last_equity,
            'completeCalendarIdentity':{k:self.packet['coverage'][0][k] for k in ('calendarVersion','calendarEvidenceHash','calendarEvidenceBounds')},
            'observationOnly':True,'checkpoint':self.snapshot()}

    def snapshot(self):
        return deepcopy({'schemaVersion':'source-score-calendar-state.v1','sourceContractHash':self.contract.contract_hash,
            'calendarHash':self.hash,'seen':self.seen,'indices':self.indices,'missing':self.missing,'closes':self.closes,
            'cursor':self.cursor,'lastOpen':self.last_open.isoformat() if self.last_open else None,
            'lastClose':self.last_close.isoformat() if self.last_close else None,'lastEquity':self.last_equity})

    @classmethod
    def restore(cls,payload,contract,packet,**kwargs):
        if isinstance(packet, dict) and packet.get('schemaVersion') == 'source-score-calendar.v2':
            from ati_shared_sdk.common.source_score_observed import ObservedSourceScoreCalendar
            return ObservedSourceScoreCalendar.restore(payload,contract,packet,**kwargs)
        result=cls(contract,packet,**kwargs)
        if (not isinstance(payload,dict) or set(payload)!=set(result.snapshot())
                or payload['schemaVersion']!='source-score-calendar-state.v1'
                or payload['sourceContractHash']!=result.contract.contract_hash or payload['calendarHash']!=result.hash):
            raise ValueError('source_calendar_checkpoint_identity')
        p=deepcopy(payload);n=len(result.rows)
        for key in ('seen','indices','missing','closes'):
            if not isinstance(p[key],list) or len(p[key])!=n:raise ValueError('source_calendar_checkpoint_shape')
        for i in range(n):
            if (type(p['seen'][i]) is not int or type(p['indices'][i]) is not int or type(p['missing'][i]) is not bool
                    or not 0<=p['seen'][i]<=p['indices'][i]+1<=result.grids[i].count
                    or (not p['missing'][i] and p['seen'][i]!=p['indices'][i]+1)):
                raise ValueError('source_calendar_checkpoint_counts')
            close=p['closes'][i]
            if close is not None:
                if (set(close)!={'sessionId','date','closeTime','equity'} or close['date']!=result.rows[i]['date']
                        or close['sessionId']!=close['date'] or instant(close['closeTime'])!=instant(result.rows[i]['sessionClose'])
                        or p['indices'][i]!=result.grids[i].count-1):
                    raise ValueError('source_calendar_checkpoint_close')
                finite(close['equity'])
        if type(p['cursor']) is not int or not 0<=p['cursor']<n:raise ValueError('source_calendar_checkpoint_cursor')
        if (p['lastOpen'] is None)!=(p['lastClose'] is None):raise ValueError('source_calendar_checkpoint_clock')
        if p['lastClose'] is not None:
            opened,closed=instant(p['lastOpen']),instant(p['lastClose'])
            if (closed-opened!=result.step or not result.history.historyOrigin<=opened<closed<=result.contract.scoreEndExclusive
                    or result.grids[p['cursor']].index_of(opened)!=p['indices'][p['cursor']]):
                raise ValueError('source_calendar_checkpoint_clock')
            finite(p['lastEquity'])
        elif p['lastEquity'] is not None or any(p['seen']):raise ValueError('source_calendar_checkpoint_clock')
        if any(p['seen'][i] or p['closes'][i] is not None for i in range(p['cursor']+1,n)):
            raise ValueError('source_calendar_checkpoint_future_observation')
        for row in p['closes']:
            if row is not None and (p['lastClose'] is None or instant(row['closeTime'])>instant(p['lastClose'])):
                raise ValueError('source_calendar_checkpoint_future_observation')
            if row is not None and instant(row['closeTime'])==instant(p['lastClose']) and not isclose(row['equity'],p['lastEquity'],rel_tol=0,abs_tol=1e-8):
                raise ValueError('source_calendar_checkpoint_equity')
        result.seen=p['seen'];result.indices=p['indices'];result.missing=p['missing'];result.closes=p['closes'];result.cursor=p['cursor']
        result.last_open=instant(p['lastOpen']) if p['lastOpen'] else None;result.last_close=instant(p['lastClose']) if p['lastClose'] else None
        result.last_equity=p['lastEquity']
        return result


def validate_session_evidence(evidence,contract,packet,*,expected_calendar_hash,history_binding):
    """Structural/economic validation inside the existing native artifact trust chain.

    The expected contract/calendar must come from the accepted native request,
    not from this evidence's self-declared hashes. This function never grants
    access or authenticates a report received from an arbitrary caller.
    """
    if not isinstance(evidence,dict) or 'checkpoint' not in evidence:
        raise ValueError('source_calendar_evidence_checkpoint_missing')
    owner=SourceScoreCalendar.restore(evidence['checkpoint'],contract,packet,
        expected_calendar_hash=expected_calendar_hash,history_binding=history_binding)
    expected=owner.report()
    if evidence!=expected:
        raise ValueError('source_calendar_evidence_changed')
    return deepcopy(expected)
