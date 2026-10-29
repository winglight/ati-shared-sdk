"""Service-free streaming host for the one historical replay kernel.

This adapter supplies state, validated execution settings and optional sealed ML
signals. Fills, fees, pending orders, Risk and EE remain in replay/economics.
"""
from __future__ import annotations
import asyncio
from collections import defaultdict
from datetime import UTC, datetime
from types import SimpleNamespace

from .audit import HistoricalReplayAudit
from .audit_owner import HistoricalAuditOwner
from .contracts import HistoricalReplayPolicies
from .economics import frozen_entry_quantities, apply_frozen_account_limits
from .contract_resolution import resolve_historical_risk, resolve_historical_exit
from .models import HistoricalExecutionConfig
from .owner_helpers import normalize_utc_datetime
from .prepared import _PreparedOwner
from .replay import replay_history_batch, HISTORICAL_REPLAY_VERSION
from .session_equity import ResearchSessionEquity, overnight_equity_allowed
from .trade_metrics import trade_metrics
from .warmup import ExecutionBars
from . import session_policy, entry_budget
from ..ee_engine import extract_ee_atr_period
from ..strategy_v3_runtime import compile_strategy_v3_exit
from ..workflow_runtime.schemas import StrategyStudioWorkflowDefinition


class HistoricalReplayRunner(HistoricalAuditOwner, _PreparedOwner):
    """Same policy core as prepared replay, with bounded input and real progress."""
    def __init__(self, *, run_id, workflow, execution, start, end, signals=None, signal_provider=None,
                 progress=None, cancellation=None, step_signal_provider=None, step_observer=None):
        workflow = StrategyStudioWorkflowDefinition.model_validate(workflow)
        if getattr(workflow.workflow_config, 'evaluation_mode', None) not in {None, 'vectorized'}:
            raise ValueError('standalone_stateful_bar_context_not_supported')
        self.run_id, self.progress_callback = run_id, progress
        self.orders, self.orders_by_source = [], {}
        self._supplied_signals = None
        self.signal_provider = signal_provider
        self._step_signal_provider = step_signal_provider
        self._step_observer = step_observer
        self._step_trade_cursor = 0
        self._step_commission = self._step_closed_quantity = 0.
        if signals is not None:
            self._supplied_signals = defaultdict(list)
            for signal in signals:
                stamp = self._coerce_timestamp(signal['timestamp'])
                if not start <= stamp < end:
                    raise ValueError('replay_signal_outside_frozen_window')
                self._supplied_signals[stamp].append(dict(signal))
        values = dict(execution)
        fill = values.get('fillModel', {'type':'next_bar_open'})
        values['fillModel'] = {'type':fill} if isinstance(fill,str) else fill
        execution = HistoricalExecutionConfig.model_validate(values)
        if execution.fill_model.type not in {'next_bar_open','bar_close'}:
            raise ValueError('standalone_fill_model_not_supported')
        self.commission_multiplier = float(values.get('commissionMultiplier',1))
        if not 1 <= self.commission_multiplier <= 10:
            raise ValueError('invalid_commission_multiplier')
        request = SimpleNamespace(execution=execution, symbols=[workflow.execution_profile.symbol],
            timeframe=workflow.execution_profile.timeframe, start_time=start, end_time=end,
            unified_runtime_shadow=None, parameters=SimpleNamespace(strategy_inputs={},workflow_variables={}))
        execution.migrate_holding_limit(request.timeframe)
        state = SimpleNamespace(request=request,summary=SimpleNamespace(progress=0,processed_bars=0,total_bars=0),
            daily_equity={},max_drawdown=0.,max_drawdown_pct=0.,persisted_trade_count=0,
            emitted_signal_count=0,first_signal_time=None,last_signal_time=None,
            stateful_signal_count=0,stateful_signal_log_count=0)
        for name in ('trades','markers','equity_curve','account_equity_path','account_risk_transitions',
                     'drawdown_curve','buy_and_hold_curve','daily_pnl','report_bars','runtime_shadow_features','runtime_shadow_signals'):
            setattr(state,name,[])
        def update(state, **kwargs):
            state.summary.processed_bars=kwargs['processed_bars']
            state.summary.total_bars=kwargs['total_bars']
        policies = HistoricalReplayPolicies(session_policy,frozen_entry_quantities,ResearchSessionEquity,
            overnight_equity_allowed,entry_budget.trading_timezone,entry_budget.limit,normalize_utc_datetime,
            update,lambda state,**kw:'Shared canonical replay')
        super().__init__(request,workflow,policies,state,cancellation)
        self._historical_observer = HistoricalReplayAudit(start=start,end=end,timeframe=request.timeframe)
        self._historical_observer.run_identity={'runId':run_id,'workflowId':workflow.workflow_id}

    def _step_snapshot(self, bar, position, cash, point_value, session, pending=None):
        from ..prop_evaluation import historical_position_equity_observation
        equity = cash
        if position is not None:
            equity, _ = historical_position_equity_observation(cash=cash,
                entry_price=position.entry_price,side=position.side,quantity=position.quantity,
                point_value=point_value,bar=bar)
        for trade in self.state.trades[self._step_trade_cursor:]:
            self._step_commission += float(trade.commission or 0)
            self._step_closed_quantity += float(trade.quantity)
        self._step_trade_cursor = len(self.state.trades)
        capacity = getattr(session, "entry_capacity", None)
        if capacity is not None:
            from .portfolio import portfolio_equity
            from .entry_capacity import EntryCapacitySnapshot
            equity, _ = portfolio_equity(capacity, cash, point_value, bar,
                timeframe=self.request.timeframe, close_timestamp=self._bar_close_timestamp)
            snapshot = EntryCapacitySnapshot.from_owner(capacity, bar["timestamp"])
            return {"cash": cash, "equity": equity, "pointValue": point_value,
                "positions": [p.to_context() for p in snapshot.positions],
                "occupiedEntries": snapshot.occupied_entries, "maxConcurrentEntries": snapshot.maximum,
                "pendingEntry": bool(snapshot.pending_entry_ids), "pendingExit": bool(snapshot.pending_exit_ids),
                "dailyEntryCounts": dict(session.risk_trade_count_by_day), "tradeCount": len(self.state.trades),
                "commission": self._step_commission, "closedQuantity": self._step_closed_quantity}
        return {"cash":cash,"equity":equity,"pointValue":point_value,
            "position":None if position is None else {
                "side":position.side,"quantity":position.quantity,"entryPrice":position.entry_price,
                "entryTime":position.entry_time,"stopLoss":position.stop_loss,
                "takeProfit":position.take_profit,"entryBarIndex":position.entry_bar_index},
            "pendingEntry":pending is not None,"dailyEntryCounts":dict(session.risk_trade_count_by_day),
            "tradeCount":len(self.state.trades),
            "commission":self._step_commission,
            "closedQuantity":self._step_closed_quantity}

    def _backtest_fill_commissions(self, execution, symbol, quantity, **kwargs):
        entry,exit_fill=super()._backtest_fill_commissions(execution,symbol,quantity,**kwargs)
        return entry*self.commission_multiplier,exit_fill*self.commission_multiplier

    def _effective_risk_spec(self, workflow, request):
        risk=apply_frozen_account_limits(resolve_historical_risk(workflow),request.execution)
        session_policy.configure(request.execution,risk,default_symbol=request.symbols[0])
        return risk

    def _try_compute_fast_signals(self, workflow, bars, request, market_data, **kwargs):
        if self.signal_provider is not None:
            by_time=defaultdict(list)
            for signal in self.signal_provider(bars):
                by_time[self._coerce_timestamp(signal['timestamp'])].append(signal)
            return [{**by_time[bar['timestamp']][0], '_backtestCandidates':by_time[bar['timestamp']]}
                    if by_time.get(bar['timestamp']) else None for bar in bars]
        if self._supplied_signals is None:
            return super()._try_compute_fast_signals(workflow,bars,request,market_data,**kwargs)
        result=[]
        for bar in bars:
            rows=self._supplied_signals.get(self._coerce_timestamp(bar['timestamp']),[])
            result.append({**rows[0],'_backtestCandidates':[dict(row) for row in rows]} if rows else None)
        return result

    async def _admit_historical_entry(self, signal, bar, session):
        # Passive observation of the shared entry gate; no substitute estimator.
        order={'sourceSignalKey':signal['sourceSignalKey'],'timestamp':str(signal['timestamp']),
            'symbol':signal.get('symbol') or self.request.symbols[0],'side':signal.get('action'),
            'status':'simulated','historicalExecution':{'state':'PENDING'}}
        self.orders.append(order)
        self.orders_by_source[order['sourceSignalKey']]=order
        self._historical_observer.admitted(signal,session,estimated=True)
        return True

    async def _persist_run_now(self, *args):
        self._check_cancel()
        if self.progress_callback is not None:
            self.progress_callback('CANONICAL_REPLAY',self.state.summary.processed_bars,
                self._declared_total_bars,unit='bars')
        self.state.report_bars.clear()
        self.state.markers.clear()

    def _validate_context_bar_clock(self, bar, step):
        stamp = bar['timestamp']
        if bar.get('start') is not None and self._coerce_timestamp(bar['start']) != stamp:
            raise ValueError('bar_start_mismatch')
        if bar.get('end') is not None and self._coerce_timestamp(bar['end']) != stamp + step:
            raise ValueError('bar_end_mismatch')
        for field in ('availableAt', 'available_at', 'eventTime', 'revisionAvailableAt', 'revision_available_at'):
            if bar.get(field) is not None and self._coerce_timestamp(bar[field]) > stamp + step:
                raise ValueError('bar_not_causally_available')

    async def run(self, batches, *, total_bars=None, unscored_context=None):
        self._declared_total_bars = total_bars
        iterator=iter(batches)
        previous=None
        session=None
        observed=0
        ee=resolve_historical_exit(self.workflow)
        prefix=[]
        requirements = None
        if unscored_context is not None:
            from .prepared import _bars, history_requirements
            from ..history_requirements import HistoryCoveragePlanner
            from datetime import timedelta
            prefix = _bars(unscored_context)
            step = timedelta(seconds=self._timeframe_seconds(self.request.timeframe))
            for bar in prefix:
                self._validate_context_bar_clock(bar, step)
                if (bar['timestamp'] + step > self.request.start_time
                        or bar.get('symbol') != self.request.symbols[0]
                        or bar.get('timeframe') != self.request.timeframe):
                    raise ValueError('invalid_unscored_context_identity_or_window')
            requirements = history_requirements(self.workflow)
        period=max(extract_ee_atr_period(ee),1)+1
        try:
            page=next(iterator,None)
            while page is not None:
                following=next(iterator,None)
                if not page or len(page)>8192:
                    raise ValueError('replay_requires_nonempty_bounded_batches')
                normalized=[]
                for raw in page:
                    bar=dict(raw)
                    stamp=self._coerce_timestamp(bar.get('timestamp') or bar.get('time'))
                    if stamp is None or (previous is not None and stamp<=previous):
                        raise ValueError('replay_bar_clock_not_strictly_ordered')
                    if not self.request.start_time<=stamp<self.request.end_time:
                        raise ValueError('replay_bar_outside_frozen_window')
                    bar['timestamp']=stamp
                    normalized.append(bar)
                    previous=stamp
                if requirements is not None:
                    normalized = _bars(normalized)
                    for bar in normalized:
                        self._validate_context_bar_clock(bar, step)
                    if any(bar.get('symbol') != self.request.symbols[0] or bar.get('timeframe') != self.request.timeframe for bar in normalized):
                        raise ValueError('scored_bar_identity_mismatch')
                context = prefix + normalized
                if requirements is not None:
                    if not observed and extract_ee_atr_period(ee) > 0 and len(prefix) < extract_ee_atr_period(ee) + 1:
                        raise ValueError('insufficient_ee_warmup')
                    for requirement in requirements.values():
                        coverage = HistoryCoveragePlanner().first_evaluation(context, requirement, normalized[0]['timestamp'])
                        if not coverage.ready:
                            raise ValueError('insufficient_causal_warmup')
                rows=ExecutionBars(normalized,history_context=context)
                market=SimpleNamespace(primary_symbol=self.request.symbols[0],primary_timeframe=self.request.timeframe,
                    primary_bars=rows,
                    bars_by_subscription={key: context for key in requirements or {}}, bars_by_key={},
                    subscriptions=[SimpleNamespace(node_id=key, symbol=self.request.symbols[0], timeframe=self.request.timeframe)
                                   for key in requirements or {}])
                session=await replay_history_batch(self,self.run_id,self.workflow,market,ee,session,
                    policies=self._historical_policies,total_bars=total_bars,final_chunk=following is None)
                observed+=len(page)
                prefix = context if requirements is not None else context[-period:]
                page=following
            if not observed or (total_bars is not None and observed!=total_bars):
                raise ValueError('replay_population_incomplete')
            trades=[trade.model_dump(by_alias=True,mode='json') for trade in self.state.trades]
            for trade in trades:
                trade['pointValue']=self._point_value(trade['symbol'])
            proof=self._historical_observer.seal(expected_bars=observed,trades=trades,orders=self.orders)
            if proof.causal['status']!='PASS':
                raise ValueError('shared_replay_audit_failed:'+','.join(proof.causal['reasons']))
            metrics=trade_metrics(trades,self.request)
            metrics['maxDrawdownPct']=self.state.max_drawdown_pct
            return {'executionCore':HISTORICAL_REPLAY_VERSION,'tradeMetrics':metrics,'tradeEvents':trades,
                'orderEvents':self.orders,'causalEvidence':proof.causal,'processedBars':observed}
        finally:
            close=getattr(iterator,'close',None)
            if close is not None:
                close()

    def _replay_notify_interval(self, page_size, total_bars=None):
        return max(1, (total_bars or page_size)//100)
