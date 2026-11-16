"""One historical portfolio of independently settled one-contract entry lots.

The bar is evaluated once. The shared replay phases own fills, costs and EE;
this owner supplies lot identity/capacity and aggregates actual mark-to-market.
No independent replays, synthetic fills or netted strategy position are used.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import time
from typing import Mapping

from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash
from ati_shared_sdk.common.order_lifecycle import assert_terminal_exit_open_available
from ati_shared_sdk.common.prop_evaluation import (
    historical_account_limit_fill,
    historical_position_equity_observation,
)
from .entry_capacity import EntryCapacityLedger, EntryCapacityScope
from .event_trace import emit_trace, trace_signal_batch, trace_source_key


def _assert_terminal_exit_opens(book):
    # Validate every lot before settling any of them at a report boundary.
    for lot in book.lots.values():
        if lot.position is not None:
            assert_terminal_exit_open_available(lot.pending_exit_order)


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False
        ).encode()
    ).hexdigest()


def bind_entry_capacity(session, workflow, request, run_id):
    spec = getattr(request.execution, "entryCapacitySpec", None)
    if spec is None:
        if session.entry_capacity is not None:
            raise ValueError("entry_capacity_contract_removed")
        return None
    if len(request.symbols) != 1 or getattr(request, "unified_runtime_shadow", None) is not None:
        raise ValueError("entry_capacity_single_instrument_native_replay_required")
    # Position-dependent features require their own explicit multi-lot contract.
    # Do not supply a flat or weighted-average strategy position to old nodes.
    for node in workflow.nodes:
        if not node.enabled:
            continue
        if (
            node.config.get("executionPositionContext") not in {None, "native_entry_capacity.v1"}
            or node.type
            in {
                "source.position",
                "source.positions",
                "source.position_context",
                "feature.position_context",
            }
            or node.config.get("entryExecutionGate") == "flat_no_pending.v1"
        ):
            raise ValueError("entry_capacity_requires_multi_lot_context_contract")
    if hasattr(request, "model_dump"):
        payload = request.model_dump(mode="json", by_alias=True)
    else:
        payload = {
            "execution": request.execution.model_dump(mode="json", by_alias=True),
            "symbols": request.symbols,
            "timeframe": request.timeframe,
            "start": request.start_time,
            "end": request.end_time,
            "parameters": vars(request.parameters),
        }
    from .prepared import engine_digest

    scope = EntryCapacityScope(
        run_id,
        execution_feedback_workflow_hash(workflow),
        _digest(payload),
        request.symbols[0],
        request.timeframe,
        spec.content_hash(),
        engine_digest(),
    )
    if session.entry_capacity is None:
        if (
            session.processed_bars
            or session.position
            or session.pending_order
            or session.pending_exit_order
        ):
            raise ValueError("entry_capacity_partial_resume_unsupported")
        session.entry_capacity = EntryCapacityLedger(scope, spec)
    session.entry_capacity.validate_scope(scope, spec)
    return session.entry_capacity


def portfolio_equity(
    book, cash, point_value, bar, *, timeframe, close_timestamp, protective_stops=False
):
    equity, adverse = cash, cash
    for position in book.open_positions:
        observed = bar
        if position.entry_time >= close_timestamp(bar, timeframe):
            # A close fill has no exposure to the completed bar's earlier range.
            observed = {**bar, "open": bar["close"], "high": bar["close"], "low": bar["close"]}
        marked, worst = historical_position_equity_observation(
            cash=0.0,
            entry_price=position.entry_price,
            side=position.side,
            quantity=position.quantity,
            point_value=point_value,
            bar=observed,
            **(
                {"protective_stop": position.stop_loss, "symbol": position.symbol}
                if protective_stops
                else {}
            ),
        )
        equity += marked
        adverse += worst
    return equity, adverse


def _sync_lot(book, lot, position, pending, pending_exit, *, receipt):
    if position is not None:
        # apply_fill already installed a newly filled lot; retain its own context.
        lot.position, lot.pending_order, lot.pending_exit_order = position, None, pending_exit
    elif lot.position is not None:
        book.apply_closed_lot(lot.order_id, exit_ref=receipt)
    elif pending is None:
        state = getattr(lot.pending_order, "state", "CANCELED")
        book.release_pending(
            lot.order_id,
            terminal_state=state
            if state in {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}
            else "REJECTED",
        )
    else:
        lot.pending_order = pending
    book.assert_invariants()


def _fill(book, order, position):
    position.entry_order["nativeLotId"] = order.order_id
    book.apply_fill(order.order_id, fill_ref="fill:" + order.order_id, position=position)


def _cancel_pending(book, session, observer, timestamp, *, owner, reason="end_of_window"):
    for lot in tuple(book.lots.values()):
        if lot.position is None:
            order = lot.pending_order
            order.state = "CANCELLED"
            orders = getattr(owner, "orders_by_source", {})
            projection = orders.get(order.signal.get("sourceSignalKey"))
            if projection is not None:
                projection["historicalExecution"] = {"state": "CANCELLED", "reason": reason}
            emit_trace(
                "ORDER_TERMINAL",
                timestamp=timestamp,
                source_key=trace_source_key(order.signal),
                orderId=order.order_id,
                lifecycleState="CANCELLED",
                appliedEntry=False,
                reason=reason,
            )
            session.filled_entry_budget.release(order.order_id)
            if session.source_session_entry_budget is not None:
                session.source_session_entry_budget.release(order.order_id)
            if observer is not None and getattr(observer, "account_recorder", None) is not None:
                observer.pending_terminal(order, timestamp)
            book.release_pending(order.order_id, terminal_state="CANCELED")


def _close_all(
    owner,
    book,
    *,
    state,
    session,
    bar,
    cash,
    point_value,
    observer,
    reason,
    rule_id=None,
    fill=None,
    risk_trigger=None,
    exit_time=None,
):
    _cancel_pending(book, session, observer, bar["timestamp"], owner=owner, reason=reason)
    for lot in tuple(book.lots.values()):
        position, cash = owner._close_position(
            state=state,
            position=lot.position,
            bar=bar,
            price=fill.price if fill is not None else float(bar["close"]),
            cash=cash,
            point_value=point_value,
            reason=reason,
            ee_rule_id=rule_id,
            **({"protection_fill": fill} if fill is not None else {}),
            **({"exit_time": exit_time} if exit_time is not None else {}),
        )
        if position is not None:
            raise ValueError("entry_capacity_account_liquidation_incomplete")
        if risk_trigger is not None:
            state.trades[-1].risk_trigger = dict(risk_trigger)
        book.apply_closed_lot(lot.order_id, exit_ref=f"{reason}:{lot.order_id}:{bar['timestamp']}")
    return cash


def _account_observation(
    owner, *, book, session, state, request, risk_spec, bar, cash, point_value, observer, intrabar
):
    equity, adverse = portfolio_equity(
        book,
        cash,
        point_value,
        bar,
        timeframe=request.timeframe,
        close_timestamp=owner._bar_close_timestamp,
        protective_stops=intrabar,
    )
    rules = session.account_rule_state
    if rules is None:
        return cash, equity, adverse
    # This projection is for account observation/liquidation-price math only.
    # No aggregate position is ever passed to the workflow, EE or trade ledger.
    from types import SimpleNamespace

    positions = book.open_positions
    quantity = sum(p.quantity for p in positions)
    aggregate = (
        SimpleNamespace(
            quantity=quantity,
            symbol=request.symbols[0],
            side=positions[0].side,
            entry_price=sum(p.entry_price * p.quantity for p in positions) / quantity,
            entry_time=min(p.entry_time for p in positions),
        )
        if quantity
        else None
    )
    if intrabar and positions:
        from .prices import protective_bar_fill

        stop_fills = []
        for lot in book.lots.values():
            p = lot.position
            if p is None or p.stop_loss is None:
                continue
            stop = protective_bar_fill(
                symbol=p.symbol,
                side=p.side,
                stop_loss=p.stop_loss,
                take_profit=None,
                open_price=float(bar["open"]),
                high=float(bar["high"]),
                low=float(bar["low"]),
            )
            if stop is not None:
                stop_fills.append((lot, stop))
        if stop_fills:
            from copy import deepcopy

            # Preview the existing account rule solely to order a protective
            # fill before a more distant account threshold. Only the real owner
            # commits observations, settlements and account transitions below.
            preview = deepcopy(rules)
            proposed = preview.advance(timestamp=bar["timestamp"], equity=adverse, balance=cash)
            if proposed.action != "allow":
                threshold = (
                    proposed.equity_floor
                    if proposed.hard_breach
                    else preview.session_start_balance - abs(preview.daily_loss_amount or 0.0)
                )
                limit = historical_account_limit_fill(
                    cash=cash,
                    entry_price=aggregate.entry_price,
                    side=aggregate.side,
                    quantity=quantity,
                    point_value=point_value,
                    trigger_equity=threshold,
                    bar=bar,
                    symbol=aggregate.symbol,
                )
                lot, stop = (
                    max(stop_fills, key=lambda pair: pair[1].price)
                    if aggregate.side == "LONG"
                    else min(stop_fills, key=lambda pair: pair[1].price)
                )
                before_limit = (
                    stop.price > limit.price
                    if aggregate.side == "LONG"
                    else stop.price < limit.price
                )
                if before_limit:
                    at_stop = {
                        **bar,
                        "open": stop.price,
                        "high": stop.price,
                        "low": stop.price,
                        "close": stop.price,
                    }
                    cash, _, _ = _account_observation(
                        owner,
                        book=book,
                        session=session,
                        state=state,
                        request=request,
                        risk_spec=risk_spec,
                        bar=at_stop,
                        cash=cash,
                        point_value=point_value,
                        observer=observer,
                        intrabar=False,
                    )
                    if lot.order_id in book.lots:
                        position, cash = owner._close_if_stop_or_target_hit(
                            state=state,
                            position=lot.position,
                            bar=bar,
                            cash=cash,
                            point_value=point_value,
                        )
                        _sync_lot(
                            book,
                            lot,
                            position,
                            None,
                            lot.pending_exit_order,
                            receipt=f"protective-before-account:{lot.order_id}:{bar['timestamp']}",
                        )
                    return _account_observation(
                        owner,
                        book=book,
                        session=session,
                        state=state,
                        request=request,
                        risk_spec=risk_spec,
                        bar=bar,
                        cash=cash,
                        point_value=point_value,
                        observer=observer,
                        intrabar=True,
                    )
    transition = rules.advance(timestamp=bar["timestamp"], equity=adverse, balance=cash)
    if observer is not None and getattr(observer, "account_recorder", None) is not None:
        observer.account_recorder.observation_portfolio(
            rules, transition, bar=bar, positions=book.open_positions, timeframe=request.timeframe
        )
    trigger = None
    if transition.new_hard_breach or transition.new_session_lock:
        trigger = {
            "type": "account_risk",
            "ruleId": owner._account_risk_rule_id(
                risk_spec,
                "equity_floor" if transition.hard_breach else "period_loss_limit",
                window=None if transition.hard_breach else "trading_session",
            ),
            "timestamp": transition.timestamp,
            "sessionDate": transition.session_date,
            "equity": transition.equity,
            "balance": transition.balance,
            "equityFloor": transition.equity_floor,
            "hardBreach": transition.hard_breach,
            "sessionLocked": transition.session_locked,
            "action": transition.action,
            "reason": "intrabar account limit" if intrabar else "account limit",
        }
        state.account_risk_transitions.append(trigger)
        state.account_equity_path.append(
            {"timestamp": bar["timestamp"].isoformat(), "equity": adverse}
        )
    if transition.action != "allow":
        threshold = (
            transition.equity_floor
            if transition.hard_breach
            else rules.session_start_balance - abs(rules.daily_loss_amount or 0.0)
        )
        fill = (
            historical_account_limit_fill(
                cash=cash,
                entry_price=aggregate.entry_price,
                side=aggregate.side,
                quantity=quantity,
                point_value=point_value,
                trigger_equity=threshold,
                bar=bar,
                symbol=aggregate.symbol,
            )
            if aggregate
            else None
        )
        cash = _close_all(
            owner,
            book,
            state=state,
            session=session,
            bar=bar,
            cash=cash,
            point_value=point_value,
            observer=observer,
            reason=transition.action,
            rule_id="account.maximum_loss_limit"
            if transition.hard_breach
            else "optional.daily_loss_limit",
            fill=fill,
            risk_trigger=trigger
            or (state.account_risk_transitions[-1] if state.account_risk_transitions else None),
            exit_time=owner._bar_close_timestamp(bar, request.timeframe),
        )
        equity = adverse = cash
    return cash, equity, adverse


async def replay_portfolio_batch(
    owner,
    *,
    run_id,
    workflow,
    market_data,
    ee_spec,
    session,
    policies,
    total_bars,
    final_chunk,
    signals,
    stateful_bar_evaluation,
    risk_spec,
    ee_atr_values,
    entry_order_spec,
    market_close_rule,
    observer,
    entry_day_timezone,
    source_entry_limit,
    entry_count_limit,
    curve_interval,
    notify_interval,
):
    from .daily_clock import daily_clock_for_request, opening_view, bind_daily_signal
    from .replay import _advance_lot_open, _advance_lot_exits, _advance_entry, _cooperate_replay

    state, request = owner._state(run_id), owner._state(run_id).request
    book = session.entry_capacity
    bars, cash, point_value, equity_peak = (
        market_data.primary_bars,
        session.cash,
        session.point_value,
        session.equity_peak,
    )
    daily_clock = daily_clock_for_request(request, market_data.primary_bars)
    last_yield = time.monotonic()
    for index, bar in enumerate(bars):
        last_yield = await _cooperate_replay(last_yield)
        source_bar = bar
        if daily_clock is not None:
            bar, session.daily_clock_previous = daily_clock.view(source_bar, session.daily_clock_previous)
        stamp, absolute = bar["timestamp"], session.processed_bars + index
        exposed_before, trade_cursor = bool(book.open_positions), len(state.trades)
        if session.execution_feedback is not None:
            session.stateful_workflow.execution_feedback_snapshot = (
                session.execution_feedback.begin_bar(absolute, stamp)
            )
        for lot in tuple(book.lots.values()):
            position, cash, pending, pending_exit = _advance_lot_open(
                owner,
                state=state,
                request=request,
                session=session,
                position=lot.position,
                pending_order=lot.pending_order,
                pending_exit_order=lot.pending_exit_order,
                bar=opening_view(bar),
                index=index,
                current_time=stamp,
                cash=cash,
                point_value=point_value,
                ee_spec=ee_spec,
                ee_atr_values=ee_atr_values,
                session_policy=policies.session_policy,
                market_close_rule=market_close_rule,
                observer=observer,
                entry_day_timezone=entry_day_timezone,
                risk_spec=risk_spec,
                portfolio_positions=lambda: book.open_positions,
                on_fill=lambda o, p: _fill(book, o, p),
            )
            _sync_lot(
                book,
                lot,
                position,
                pending,
                pending_exit,
                receipt=f"open:{lot.order_id}:{absolute}",
            )
        if daily_clock is not None:
            stamp = bar["end"]
        raw_signal = signals[index] if signals is not None else None
        if stateful_bar_evaluation:
            from .entry_capacity import EntryCapacitySnapshot

            session.stateful_workflow.entry_capacity_snapshot = EntryCapacitySnapshot.from_owner(
                book, stamp
            )
            # The adapter projects actual lots from this owner capability.
            raw_signal = await owner._run_stateful_workflow_bar(
                workflow,
                bars,
                index,
                request,
                market_data,
                None,
                replay_context=session.stateful_workflow,
            )
            if raw_signal is not None:
                state.stateful_signal_count += 1
        elif signals is None:
            raise ValueError("entry_capacity_signal_provider_unavailable")
        if getattr(owner, "_step_signal_provider", None) is not None:
            raw_signal = owner._step_signal_provider(
                dict(source_bar), owner._step_snapshot(bar, None, cash, point_value, session, None)
            )
        raw_signal = bind_daily_signal(raw_signal, bar)
        if isinstance(raw_signal, Mapping):
            state.emitted_signal_count += 1
            signal_time = owner._signal_timestamp_value(raw_signal)
            if signal_time:
                text = (
                    signal_time.isoformat()
                    if isinstance(signal_time, datetime)
                    else str(signal_time)
                )
                state.first_signal_time = state.first_signal_time or text
                state.last_signal_time = text
        raw_signal = policies.frozen_entry_quantities(request.execution, raw_signal)
        if observer is not None:
            raw_signal = observer.source_batch(
                raw_signal,
                bar,
                absolute,
                position=next(iter(book.open_positions), None),
                pending=next(iter(book.pending_entries), None),
                capacity=book,
            )
        raw_signal = trace_signal_batch(raw_signal, bar, absolute)
        candidates = (
            raw_signal.get("_backtestCandidates", [raw_signal])
            if isinstance(raw_signal, Mapping)
            else []
        )
        # Freeze against the source observation, before this event can exit lots.
        entry_candidates = []
        blocked_candidates = []
        for signal in candidates:
            if not owner._is_entry_signal(signal):
                continue
            side = str(signal.get("side") or signal.get("action") or "").upper()
            side = (
                "long"
                if side in {"BUY", "LONG"}
                else "short"
                if side in {"SELL", "SHORT"}
                else None
            )
            if side is None:
                continue
            reason = book.admission_reason(side)
            if reason is not None:
                blocked_candidates.append((signal, reason))
                emit_trace(
                    "EXECUTION_GATE",
                    timestamp=stamp,
                    source_key=trace_source_key(signal),
                    contract="entry_capacity.v1",
                    reason=reason,
                    occupiedEntries=book.occupied_entries,
                )
            else:
                entry_candidates.append((signal, side))
        cash, _, _ = _account_observation(
            owner,
            book=book,
            session=session,
            state=state,
            request=request,
            risk_spec=risk_spec,
            bar=bar,
            cash=cash,
            point_value=point_value,
            observer=observer,
            intrabar=True,
        )
        if observer is not None and getattr(observer, "account_recorder", None) is not None:
            for signal, reason in blocked_candidates:
                observer.entry_gate(
                    signal,
                    allowed=False,
                    reason=reason,
                    position=next(iter(book.open_positions), None),
                    pending=next(iter(book.pending_entries), None),
                    event_time=owner._bar_close_timestamp(bar, request.timeframe),
                )
        for lot in tuple(book.lots.values()):
            if lot.position is None:
                continue
            signal = owner._select_backtest_signal(raw_signal, position=lot.position)
            position, cash, pending, pending_exit, _ = _advance_lot_exits(
                owner,
                state=state,
                request=request,
                session=session,
                position=lot.position,
                pending_order=None,
                pending_exit_order=lot.pending_exit_order,
                bar=bar,
                index=index,
                current_time=stamp,
                cash=cash,
                point_value=point_value,
                signal=signal,
                raw_signal=raw_signal,
                ee_spec=ee_spec,
                ee_atr_values=ee_atr_values,
                session_policy=policies.session_policy,
                market_close_rule=market_close_rule,
                risk_spec=risk_spec,
                order_spec={},
                observer=observer,
            )
            _sync_lot(
                book,
                lot,
                position,
                pending,
                pending_exit,
                receipt=f"exit:{lot.order_id}:{absolute}",
            )
        for signal, side in entry_candidates:
            reason = book.admission_reason(side)
            if reason is not None:
                if observer is not None and getattr(observer, "account_recorder", None) is not None:
                    observer.account_recorder.capacity_gate(
                        signal,
                        capacity=book,
                        reason=reason,
                        event_time=owner._bar_close_timestamp(bar, request.timeframe),
                    )
                continue
            reserved = []

            def reserve(order):
                existing = order.order_id in book.order_identities
                lot = book.reserve(
                    order.order_id,
                    side=side,
                    identity_hash=_digest(order.signal),
                    pending_order=order,
                )
                if existing:
                    return False
                reserved.append(lot)
                return True

            position, cash, pending, pending_exit, _ = await _advance_entry(
                owner,
                state=state,
                request=request,
                session=session,
                signal=signal,
                position=None,
                pending_order=None,
                pending_exit_order=None,
                bar=bar,
                index=index,
                current_time=stamp,
                cash=cash,
                point_value=point_value,
                ee_spec=ee_spec,
                ee_atr_values=ee_atr_values,
                session_policy=policies.session_policy,
                market_close_rule=market_close_rule,
                risk_spec=risk_spec,
                entry_order_spec=entry_order_spec,
                observer=observer,
                entry_day_timezone=entry_day_timezone,
                source_entry_limit=source_entry_limit,
                entry_count_limit=entry_count_limit,
                risk_entry_limit=policies.daily_entry_limit(risk_spec),
                account_rules_allow_entry=session.account_rule_state is None
                or (
                    not session.account_rule_state.hard_breach
                    and not session.account_rule_state.session_locked
                ),
                portfolio_positions=lambda: book.open_positions,
                on_reserve=reserve,
                on_fill=lambda o, p: _fill(book, o, p),
            )
            if reserved:
                _sync_lot(
                    book,
                    reserved[0],
                    position,
                    pending,
                    pending_exit,
                    receipt=f"entry:{reserved[0].order_id}:{absolute}",
                )
        cash, equity, risk_equity = _account_observation(
            owner,
            book=book,
            session=session,
            state=state,
            request=request,
            risk_spec=risk_spec,
            bar=bar,
            cash=cash,
            point_value=point_value,
            observer=observer,
            intrabar=False,
        )
        state.account_equity_path.append({"timestamp": stamp.isoformat(), "equity": risk_equity})
        if observer is not None:
            observer.account_observed()
        equity_peak = max(equity_peak, equity)
        drawdown = equity_peak - equity
        state.max_drawdown = max(state.max_drawdown, drawdown)
        if equity_peak:
            state.max_drawdown_pct = max(state.max_drawdown_pct, drawdown / equity_peak)
        if state.session_equity is not None:
            state.session_equity.observe_bar(
                bar,
                equity=equity,
                cash=cash,
                exposed_before=exposed_before,
                exposed_after=bool(book.open_positions),
                trades=state.trades[trade_cursor:],
            )
        if state.data_day_equity is not None:
            state.data_day_equity.observe_bar(
                bar, equity=equity, trades=state.trades[trade_cursor:]
            )
        from zoneinfo import ZoneInfo

        state.daily_equity[
            policies.normalize_utc_datetime(stamp)
            .astimezone(ZoneInfo("America/New_York"))
            .date()
            .isoformat()
        ] = equity
        if index == 0 or index == len(bars) - 1 or index % curve_interval == 0:
            state.equity_curve.append({"time": stamp.isoformat(), "value": equity})
            state.drawdown_curve.append({"time": stamp.isoformat(), "value": drawdown})
        if (
            book.open_positions
            and request.execution.flatten_at_end
            and state.session_equity is not None
            and state.session_equity.is_final_session_close(bar)
        ):
            _assert_terminal_exit_opens(book)
            for position in book.open_positions:
                policies.session_policy.assert_complete(
                    request.execution,
                    position.entry_time,
                    request.timeframe,
                    request.end_time,
                    symbol=position.symbol,
                )
            cash = _close_all(
                owner,
                book,
                state=state,
                session=session,
                bar=bar,
                cash=cash,
                point_value=point_value,
                observer=observer,
                reason="flatten_at_end",
                exit_time=owner._bar_close_timestamp(bar, request.timeframe),
            )
            equity_peak = owner._record_terminal_equity(state, bar, cash, equity_peak)
            await owner._persist_pending_trades(run_id)
        if getattr(owner, "_step_observer", None) is not None:
            owner._step_observer(
                dict(bar), owner._step_snapshot(bar, None, cash, point_value, session, None)
            )
        state.summary.processed_bars, state.summary.current_bar_time = absolute + 1, stamp
        policies.update_replay_progress(
            state,
            batch_processed=index + 1,
            batch_total=len(bars),
            processed_bars=absolute + 1,
            total_bars=total_bars or len(bars),
        )
        state.summary.live_trade_count = len(state.trades)
        if index % notify_interval == 0 or index == len(bars) - 1:
            state.summary.status_message = owner._virtual_chunk_status_prefix(
                state
            ) + policies.replay_bar_status(
                state,
                batch_processed=index + 1,
                batch_total=len(bars),
                processed_bars=absolute + 1,
                total_bars=total_bars or len(bars),
            )
            state.summary.updated_at = datetime.now(UTC)
            await owner._persist_run_now(run_id)
            await owner._notify(run_id)
        if session.execution_feedback is not None:
            session.execution_feedback.commit_bar(absolute)
        book.assert_invariants()
    terminal_bar = bar if daily_clock is not None and bars else (bars[-1] if bars else None)
    if final_chunk:
        _assert_terminal_exit_opens(book)
        for position in book.open_positions:
            policies.session_policy.assert_complete(
                request.execution,
                position.entry_time,
                request.timeframe,
                request.end_time,
                symbol=position.symbol,
            )
        if request.execution.flatten_at_end and book.open_positions:
            cash = _close_all(
                owner,
                book,
                state=state,
                session=session,
                bar=terminal_bar,
                cash=cash,
                point_value=point_value,
                observer=observer,
                reason="flatten_at_end",
                exit_time=owner._bar_close_timestamp(terminal_bar, request.timeframe),
            )
            equity_peak = owner._record_terminal_equity(state, terminal_bar, cash, equity_peak)
            await owner._persist_pending_trades(run_id)
    if final_chunk and bars:
        _cancel_pending(
            book,
            session,
            observer,
            owner._bar_close_timestamp(terminal_bar, request.timeframe),
            owner=owner,
        )
    session.cash, session.equity_peak = cash, equity_peak
    if bars:
        session.previous_bar_ee_atr = ee_atr_values[-1] if ee_atr_values else None
    session.processed_bars += len(bars)
    return session


