"""Source-specific prefix trading and independent MTM scoring primitives.

This module does not authorize a provider read or replace a frozen research
window. The Cloud admission adapter must prove its authorizedRead interval
against the frozen owner before enabling this contract. Prefix economics stay
in the original account; no synthetic flatten/reopen or cash reset occurs.
"""
from __future__ import annotations

from datetime import datetime, UTC
import hashlib
import json
import math
from decimal import Decimal
from zoneinfo import ZoneInfo
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, model_serializer


def instant(value):
    result=value if isinstance(value,datetime) else datetime.fromisoformat(str(value).replace('Z','+00:00'))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError('source_scoring_aware_clock_required')
    return result.astimezone(UTC)


def finite(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
        raise ValueError('source_scoring_nonfinite_accounting')
    return float(value)


class SourceScoringContract(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True,strict=True,revalidate_instances='always')
    schemaVersion: Literal['source-prefix-scoring.v1']='source-prefix-scoring.v1'
    sourceFeeOverrideHash: str | None=Field(default=None,pattern=r'^[0-9a-f]{64}$')
    historyBindingHash: str=Field(pattern=r'^[0-9a-f]{64}$')
    frozenAuthorizationHash: str=Field(pattern=r'^[0-9a-f]{64}$')
    scope: Literal['DEVELOPMENT']='DEVELOPMENT'
    sourceCalendarHash: str | None=Field(default=None,pattern=r'^[0-9a-f]{64}$')
    authorizedReadStart: datetime
    authorizedReadEndExclusive: datetime
    historyOrigin: datetime
    scoreStart: datetime
    scoreEndExclusive: datetime
    accountingBasis: Literal['ACTUAL_OPEN_MTM_TO_ACTUAL_CLOSE_MTM']='ACTUAL_OPEN_MTM_TO_ACTUAL_CLOSE_MTM'

    @field_validator('authorizedReadStart','authorizedReadEndExclusive','historyOrigin','scoreStart','scoreEndExclusive',mode='before')
    @classmethod
    def clocks(cls,value):return instant(value)

    @model_validator(mode='after')
    def bounds(self):
        if not self.authorizedReadStart <= self.scoreStart < self.scoreEndExclusive <= self.authorizedReadEndExclusive:
            raise ValueError('source_scoring_outside_authorized_read')
        return self

    @model_serializer(mode='wrap')
    def preserve_legacy_fee_absence(self, handler):
        result = handler(self)
        if self.sourceFeeOverrideHash is None:
            result.pop('sourceFeeOverrideHash', None)
        return result

    @property
    def contract_hash(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode='json'),sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


class SourceScoreLedger:
    """A projection, not a second account. Persist alongside source checkpoints.

    scoreStart must be an actual bar opening label and scoreEndExclusive an
    actual close. Missing boundaries are errors, never guessed calendar values.
    Opening baseline is taken BEFORE any stop/target or close-tick orders.
    Thus the carried position's overnight gap to the score opening is excluded,
    while all economic changes from that opening onward are included.
    """
    def __init__(self,contract,*,calendar=None,history_binding=None,fee_override=None):
        self.contract=SourceScoringContract.model_validate(contract)
        self.fee_per_side = 0.5
        if fee_override is None:
            if self.contract.sourceFeeOverrideHash is not None:
                raise ValueError('source_scoring_fee_override_required')
        else:
            from ati_shared_sdk.common.source_execution_fees import (
                SourceExecutionFeeOverride, fee_override_per_side)
            override = SourceExecutionFeeOverride.model_validate(fee_override)
            self.fee_per_side = fee_override_per_side(override)
            if self.contract.sourceFeeOverrideHash != override.override_hash:
                raise ValueError('source_scoring_fee_override_mismatch')
        self.calendar=None
        if self.contract.sourceCalendarHash is not None:
            from ati_shared_sdk.common.source_score_calendar import SourceScoreCalendar
            self.calendar=SourceScoreCalendar(self.contract,calendar,expected_calendar_hash=self.contract.sourceCalendarHash,history_binding=history_binding)
        elif calendar is not None:
            raise ValueError('source_scoring_calendar_without_binding')
        self.last_accounting=None
        self.baseline=None
        self.ending=None
        self.last_open=None
        self.last_close=None
        self.peak=None
        self.max_drawdown=0.0
        self.max_drawdown_pct=0.0
        self.scored_bars=0
        self.pending_open=None
        self.pending_close=None
        self.carry=None
        self.closed_attributions=[]
        self.days={}
        self.equity_curve=[]
        self.drawdown_curve=[]
        self.window_commission=0.0
        self.activity_counts={'signals':0,'entrySignals':0,'filledOrders':0}
        self.entry_suppressed_at_exhaustion = False

    def before_bar(self,*,opened,closed,cash,mark,position,point_value):
        opened,closed=instant(opened),instant(closed)
        c=self.contract
        if self.pending_open is not None or not c.historyOrigin <= opened < closed <= c.authorizedReadEndExclusive:
            raise ValueError('source_scoring_bar_outside_authorized_read')
        if self.last_close is not None and opened < self.last_close:
            raise ValueError('source_scoring_repeated_or_overlapping_bar')
        if opened < c.scoreStart < closed or opened < c.scoreEndExclusive < closed:
            raise ValueError('source_scoring_boundary_splits_bar')
        if opened >= c.scoreStart and self.baseline is None:
            mark_observed_at=opened
            if opened != c.scoreStart:
                if self.calendar is None or self.last_accounting is None or self.last_close>c.scoreStart:
                    raise ValueError('source_scoring_start_bar_missing')
                self.calendar.assert_closed_gap(self.last_close,opened)
                cash=self.last_accounting['cash'];mark=self.last_accounting['mark']
                mark_observed_at=self.last_close
            cash,mark,point_value=finite(cash),finite(mark),finite(point_value)
            equity=cash
            if position is not None:
                quantity=finite(position.quantity);entry=finite(position.entry_price)
                if position.side not in {'LONG','SHORT'} or quantity<=0 or point_value<=0:
                    raise ValueError('source_scoring_position_invalid')
                unrealized=(1 if position.side=='LONG' else -1)*quantity*point_value*(mark-entry)
                fee=finite(position.entry_order['sourceEntryCommissionPaid'])
                if not math.isclose(fee,self.fee_per_side,rel_tol=0,abs_tol=1e-8):
                    raise ValueError('source_scoring_carry_fee_mismatch')
                equity+=unrealized
                self.carry={'entryTime':instant(position.entry_time).isoformat(),'side':position.side,
                            'preWindowPnl':unrealized-fee}
            self.baseline={'timestamp':c.scoreStart.isoformat(),'markObservedAt':mark_observed_at.isoformat(),'cash':cash,'equity':equity,'mark':mark}
            self.peak=equity
        if opened>=c.scoreEndExclusive:
            raise ValueError('source_scoring_replay_after_score_end')
        self.pending_open=opened
        self.pending_close=closed
        return c.scoreStart <= opened and closed <= c.scoreEndExclusive

    def after_bar(self,*,closed,cash,equity,trades,new_entry_commission=0.0,mark=None,
                  emitted_signals=None,entry_signals=None,filled_orders=None,entry_suppressed_at_exhaustion=False):
        closed=instant(closed);cash=finite(cash);equity=finite(equity)
        if self.pending_open is None or closed!=self.pending_close:
            raise ValueError('source_scoring_missing_open_observation')
        opened=self.pending_open
        self.pending_open=None
        self.pending_close=None
        self.last_open=opened;self.last_close=closed
        if self.calendar is not None:
            self.calendar.observe(opened=opened,closed=closed,equity=equity)
            self.last_accounting={'cash':cash,'equity':equity,'mark':finite(mark),'timestamp':closed.isoformat()}
        if opened < self.contract.scoreStart:return
        if self.baseline is None or closed>self.contract.scoreEndExclusive:
            raise ValueError('source_scoring_invalid_close')
        if entry_suppressed_at_exhaustion:
            if equity > 0 or entry_signals != 1 or emitted_signals != 1 or not trades or new_entry_commission != 0:
                raise ValueError('source_scoring_exhaustion_entry_accounting')
            self.entry_suppressed_at_exhaustion = True
        observed={'signals':emitted_signals,'entrySignals':entry_signals,'filledOrders':filled_orders}
        for name,value in observed.items():
            if value is not None and (type(value) is not int or value<0):
                raise ValueError('source_scoring_activity_count_invalid')
            prior=self.activity_counts[name]
            self.activity_counts[name]=prior+value if prior is not None and value is not None else None
        self.window_commission=float(Decimal(str(self.window_commission))+Decimal(str(finite(new_entry_commission))))
        for trade in trades:
            pnl=finite(trade.pnl)
            total_fee=finite(trade.commission)
            if not math.isclose(total_fee,2*self.fee_per_side,rel_tol=0,abs_tol=1e-8):
                raise ValueError('source_scoring_unexpected_trade_fee')
            window_fee=total_fee
            carried=False
            self.window_commission=float(Decimal(str(self.window_commission))+Decimal(str(self.fee_per_side)))
            entry_time=instant(trade.entry_time).isoformat()
            if self.carry is not None and entry_time==self.carry['entryTime']:
                if trade.side!=self.carry['side']:
                    raise ValueError('source_scoring_carry_identity_mismatch')
                carried=True
                pnl-=self.carry['preWindowPnl']
                window_fee-=self.fee_per_side
                self.carry=None
            elif instant(trade.entry_time)<self.contract.scoreStart:
                raise ValueError('source_scoring_unmatched_prefix_trade')
            self.closed_attributions.append({'entryTime':entry_time,'exitTime':instant(trade.exit_time).isoformat(),
                                            'lifecyclePnl':finite(trade.pnl),'windowPnl':pnl,
                                            'windowCommission':window_fee,'carriedAtScoreStart':carried,
                                            'holdingSeconds':(instant(trade.exit_time)-max(instant(trade.entry_time),self.contract.scoreStart)).total_seconds()})
        self.ending={'timestamp':closed.isoformat(),'cash':cash,'equity':equity}
        self.peak=max(self.peak,equity)
        drawdown=self.peak-equity
        self.max_drawdown=max(self.max_drawdown,drawdown)
        if self.peak>0:self.max_drawdown_pct=max(self.max_drawdown_pct,drawdown/self.peak)
        label=opened.astimezone(ZoneInfo('America/New_York')).date().isoformat()
        previous=self.days.get(label)
        baseline=(previous['startEquity'] if previous else
                  next(reversed(self.days.values()))['equity'] if self.days else self.baseline['equity'])
        self.days[label]={'date':label,'observedBarCount':(previous['observedBarCount'] if previous else 0)+1,
                          'startEquity':baseline,'equity':equity,'pnl':equity-baseline}
        if previous is not None:
            self.equity_curve[-1]={'time':closed.isoformat(),'value':equity}
            self.drawdown_curve[-1]={'time':closed.isoformat(),'value':drawdown}
        else:
            self.equity_curve.append({'time':closed.isoformat(),'value':equity})
            self.drawdown_curve.append({'time':closed.isoformat(),'value':drawdown})
        self.scored_bars+=1

    def report(self, *, account_exhausted=False):
        actual_end = self.contract.scoreEndExclusive
        termination = None
        if account_exhausted:
            if (self.ending is None or self.last_close is None or self.ending['equity'] > 0
                    or instant(self.ending['timestamp']) != self.last_close):
                raise ValueError('source_scoring_exhaustion_unverified')
            if self.calendar is not None:
                self.calendar.validate_replay_through_terminal_mark()
            actual_end = self.last_close
            termination = {'reason': 'ACCOUNT_EQUITY_EXHAUSTED', 'observedAt': actual_end.isoformat(),
                'cash': self.ending['cash'], 'equity': self.ending['equity'],
                'requestedEndExclusive': self.contract.scoreEndExclusive.isoformat(),
                'entrySuppressed': self.entry_suppressed_at_exhaustion}
        elif self.last_close is not None and self.last_close<self.contract.scoreEndExclusive and self.calendar is not None:
            self.calendar.assert_closed_gap(self.last_close,self.contract.scoreEndExclusive)
        baseline=self.baseline;ending=self.ending
        if (baseline is None and self.calendar is not None and self.last_accounting is not None
                and self.last_close<=self.contract.scoreStart):
            self.calendar.assert_closed_gap(self.last_close,self.contract.scoreEndExclusive)
            baseline={'timestamp':self.contract.scoreStart.isoformat(),'markObservedAt':self.last_close.isoformat(),
                      **{k:self.last_accounting[k] for k in ('cash','equity','mark')}}
            ending={k:self.last_accounting[k] for k in ('timestamp','cash','equity')}
        if self.pending_open is not None or baseline is None or ending is None or (self.last_close!=actual_end and self.calendar is None):
            raise ValueError('source_scoring_incomplete_window')
        pnl=ending['equity']-baseline['equity']
        return {'schemaVersion':'source-window-accounting.v1','contractHash':self.contract.contract_hash,
                'baseline':dict(baseline),'ending':{**ending,'timestamp':actual_end.isoformat(),'markObservedAt':ending['timestamp']},'asOf':actual_end.isoformat(),'netPnl':pnl,
                **({'sourceSessionEvidence':self.calendar.report()} if self.calendar is not None and not account_exhausted else {}),
                **({'termination': termination} if termination else {}),
                'return':pnl/baseline['equity'] if baseline['equity']>0 and not account_exhausted else None,
                'maxDrawdown':self.max_drawdown,'maxDrawdownPct':self.max_drawdown_pct,
                'activityCounts':dict(self.activity_counts),'scoredBars':self.scored_bars,'closedTradeAttributions':[dict(t) for t in self.closed_attributions],
                'openCarry':dict(self.carry) if self.carry else None,
                'lifecycleTradeRecordsUnchanged':True,'windowCommission':self.window_commission,
                'dataDayEquity':[dict(v) for v in self.days.values()],
                'equityCurve':[dict(v) for v in self.equity_curve],
                'drawdownCurve':[dict(v) for v in self.drawdown_curve],
                'curveSampling':'OBSERVED_DATA_DAY_LAST_CLOSE',
                'drawdownObservation':'ALL_SCORED_BAR_CLOSES'}

    def snapshot(self):
        if self.pending_open is not None:
            raise ValueError('source_scoring_checkpoint_inside_bar')
        payload={'schemaVersion':'source-score-state.v1','contractHash':self.contract.contract_hash,
                 'baseline':self.baseline,'ending':self.ending,
                 'lastOpen':self.last_open.isoformat() if self.last_open else None,
                 'lastClose':self.last_close.isoformat() if self.last_close else None,
                 'peak':self.peak,'maxDrawdown':self.max_drawdown,'maxDrawdownPct':self.max_drawdown_pct,
                 'scoredBars':self.scored_bars,'carry':self.carry,'closedAttributions':self.closed_attributions,
                 'days':self.days,'equityCurve':self.equity_curve,'drawdownCurve':self.drawdown_curve,
                 'windowCommission':self.window_commission,'lastAccounting':self.last_accounting,
                 'activityCounts':dict(self.activity_counts),
                 **({'entrySuppressedAtExhaustion': True} if self.entry_suppressed_at_exhaustion else {}),
                 'calendar':self.calendar.snapshot() if self.calendar is not None else None}
        # JSON round-trip returns a detached transport-safe object.
        return json.loads(json.dumps(payload,allow_nan=False))

    @classmethod
    def restore(cls,payload,contract,*,calendar=None,history_binding=None,fee_override=None):
        result=cls(contract,calendar=calendar,history_binding=history_binding,fee_override=fee_override)
        if isinstance(payload,dict) and 'activityCounts' not in payload:
            payload={**payload,'activityCounts':{key:(0 if payload.get('scoredBars')==0 else None)
                for key in ('signals','entrySignals','filledOrders')}}
        expected=set(result.snapshot())
        if (not isinstance(payload,dict) or set(payload) - {'entrySuppressedAtExhaustion'} != expected
                or ('entrySuppressedAtExhaustion' in payload and payload['entrySuppressedAtExhaustion'] is not True)
                or payload['schemaVersion']!='source-score-state.v1'
                or payload['contractHash']!=result.contract.contract_hash
                or type(payload['scoredBars']) is not int or payload['scoredBars']<0):
            raise ValueError('source_scoring_checkpoint_identity')
        # Reject non-JSON and nonfinite checkpoint values before assigning state.
        p=json.loads(json.dumps(payload,allow_nan=False))
        last_open=instant(p['lastOpen']) if p['lastOpen'] else None
        last_close=instant(p['lastClose']) if p['lastClose'] else None
        if ((last_open is None)!=(last_close is None) or (last_open is not None and not
            result.contract.historyOrigin<=last_open<last_close<=result.contract.scoreEndExclusive)):
            raise ValueError('source_scoring_checkpoint_clock')
        for name in ('maxDrawdown','maxDrawdownPct'):
            if finite(p[name])<0:raise ValueError('source_scoring_checkpoint_drawdown')
        if p['baseline'] is None:
            if (p['scoredBars'] or p['ending'] is not None or p['peak'] is not None
                    or p['carry'] is not None or p['closedAttributions'] or
                    (last_close is not None and last_close>result.contract.scoreStart)):
                raise ValueError('source_scoring_checkpoint_unstarted')
        else:
            if (p['scoredBars']<=0 or not isinstance(p['baseline'],dict)
                    or set(p['baseline'])!={'timestamp','markObservedAt','cash','equity','mark'}
                    or instant(p['baseline']['timestamp'])!=result.contract.scoreStart
                    or not isinstance(p['ending'],dict) or set(p['ending'])!={'timestamp','cash','equity'}
                    or instant(p['ending']['timestamp'])!=last_close
                    or last_open<result.contract.scoreStart):
                raise ValueError('source_scoring_checkpoint_observation')
            for obs in (p['baseline'],p['ending']):
                finite(obs['cash']);finite(obs['equity'])
            finite(p['baseline']['mark'])
            if finite(p['peak'])<max(p['baseline']['equity'],p['ending']['equity']):
                raise ValueError('source_scoring_checkpoint_peak')
        if p['carry'] is not None:
            if (not isinstance(p['carry'],dict) or set(p['carry'])!={'entryTime','side','preWindowPnl'}
                    or p['carry']['side'] not in {'LONG','SHORT'}
                    or instant(p['carry']['entryTime'])>result.contract.scoreStart):
                raise ValueError('source_scoring_checkpoint_carry')
            finite(p['carry']['preWindowPnl'])
        if not isinstance(p['closedAttributions'],list):
            raise ValueError('source_scoring_checkpoint_trades')
        for row in p['closedAttributions']:
            if (not isinstance(row,dict) or set(row)!={'entryTime','exitTime','lifecyclePnl','windowPnl','windowCommission','holdingSeconds','carriedAtScoreStart'}
                    or not result.contract.scoreStart<=instant(row['exitTime'])<=last_close
                    or instant(row['entryTime'])>instant(row['exitTime'])):
                raise ValueError('source_scoring_checkpoint_trades')
            finite(row['lifecyclePnl']);finite(row['windowPnl']);finite(row['windowCommission']);finite(row['holdingSeconds'])
            if type(row['carriedAtScoreStart']) is not bool:
                raise ValueError('source_scoring_checkpoint_carry_flag')
            adjustment=(p['baseline']['equity']-p['baseline']['cash']-result.fee_per_side) if row['carriedAtScoreStart'] else 0.0
            if not math.isclose(row['windowPnl'],row['lifecyclePnl']-adjustment,rel_tol=0,abs_tol=1e-8):
                raise ValueError('source_scoring_checkpoint_attribution')
        if sum(row['carriedAtScoreStart'] for row in p['closedAttributions'])>1:
            raise ValueError('source_scoring_checkpoint_duplicate_carry')
        if (finite(p['windowCommission'])<0 or not isinstance(p['days'],dict)
                or not isinstance(p['equityCurve'],list) or not isinstance(p['drawdownCurve'],list)
                or len(p['equityCurve'])!=len(p['days']) or len(p['drawdownCurve'])!=len(p['days'])):
            raise ValueError('source_scoring_checkpoint_curves')
        for eq,dd in zip(p['equityCurve'],p['drawdownCurve']):
            if set(eq)!={'time','value'} or set(dd)!={'time','value'} or eq['time']!=dd['time']:
                raise ValueError('source_scoring_checkpoint_curves')
            if not result.contract.scoreStart<instant(eq['time'])<=last_close:
                raise ValueError('source_scoring_checkpoint_curve_clock')
            finite(eq['value']);finite(dd['value'])
        if p['scoredBars'] and (p['equityCurve'][-1]['value']!=p['ending']['equity']
                or instant(p['equityCurve'][-1]['time'])!=last_close):
            raise ValueError('source_scoring_checkpoint_curve_ending')
        if sum(v['observedBarCount'] for v in p['days'].values())!=p['scoredBars']:
            raise ValueError('source_scoring_checkpoint_day_count')
        if result.calendar is not None:
            from ati_shared_sdk.common.source_score_calendar import SourceScoreCalendar
            result.calendar=SourceScoreCalendar.restore(p['calendar'],result.contract,calendar,
                expected_calendar_hash=result.contract.sourceCalendarHash,history_binding=history_binding)
            result.last_accounting=p['lastAccounting']
            if last_close is not None:
                if (not isinstance(result.last_accounting,dict) or instant(result.last_accounting['timestamp'])!=last_close
                        or result.calendar.last_close!=last_close or result.calendar.last_equity!=result.last_accounting['equity']):
                    raise ValueError('source_scoring_calendar_accounting_mismatch')
                finite(result.last_accounting['mark']);finite(result.last_accounting['cash'])
            if p['baseline'] is not None:
                observed=instant(p['baseline']['markObservedAt'])
                if observed>result.contract.scoreStart:
                    raise ValueError('source_scoring_baseline_future_mark')
                if hasattr(result.calendar, 'validate_score_baseline'):
                    result.calendar.validate_score_baseline(observed)
                else:
                    result.calendar.assert_closed_gap(observed,result.contract.scoreStart)
        elif p['calendar'] is not None or p['lastAccounting'] is not None:
            raise ValueError('source_scoring_unexpected_calendar_checkpoint')
        counts=p['activityCounts']
        if (not isinstance(counts,dict) or set(counts)!={'signals','entrySignals','filledOrders'}
                or any(v is not None and (type(v) is not int or v<0) for v in counts.values())
                or (counts['signals'] is not None and counts['entrySignals'] is not None
                    and counts['entrySignals']>counts['signals'])):
            raise ValueError('source_scoring_checkpoint_activity')
        # The verified source fee owner fixes an equal fee for each side; all
        # emitted source intents are market entries, and no rejected/pending
        # entry path. Verify observed counters, never synthesize missing ones.
        amount=finite(p['windowCommission'])
        fills=round(amount/result.fee_per_side)
        entries=fills-len(p['closedAttributions'])
        suppressed = p.get('entrySuppressedAtExhaustion', False)
        if suppressed and (p['ending'] is None or p['ending']['equity'] > 0 or not p['closedAttributions']
                or instant(p['closedAttributions'][-1]['exitTime']) != last_close):
            raise ValueError('source_scoring_exhaustion_entry_accounting')
        expected_counts={'filledOrders':fills,'entrySignals':entries + int(suppressed),'signals':entries + int(suppressed)}
        if (not math.isclose(amount,fills*result.fee_per_side,rel_tol=0,abs_tol=1e-8) or entries<0 or any(value is not None and value!=expected_counts[key]
                for key,value in counts.items())):
            raise ValueError('source_scoring_checkpoint_activity_accounting')
        result.activity_counts=dict(counts)
        result.entry_suppressed_at_exhaustion = suppressed
        result.days=p['days'];result.equity_curve=p['equityCurve'];result.drawdown_curve=p['drawdownCurve']
        result.window_commission=p['windowCommission']
        result.baseline=p['baseline'];result.ending=p['ending']
        result.last_open=last_open;result.last_close=last_close
        result.peak=p['peak'];result.max_drawdown=p['maxDrawdown'];result.max_drawdown_pct=p['maxDrawdownPct']
        result.scored_bars=p['scoredBars'];result.carry=p['carry'];result.closed_attributions=p['closedAttributions']
        return result

