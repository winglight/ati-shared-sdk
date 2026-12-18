"""One historical batch loop for Backtest and Simulation.

The owner supplies bounded workflow inputs, economic policies, result observers
and task progress; this core carries positions, pending orders and account state
through consecutive batches. No task-detail persistence belongs here.
"""

from __future__ import annotations
import asyncio
import contextlib
from copy import deepcopy
import math
import time
from datetime import UTC, datetime
from typing import Any, Mapping
from ati_shared_sdk.common.ee_engine import (
    EEMarketSnapshot,
    ee_signal_context_from_action,
    ee_completed_bar_fields,
    evaluate_ee,
)
from ati_shared_sdk.common.order_lifecycle import (
    PendingEntryOrder,
    _exact_next_open_epoch,
    _next_open_clock,
    PendingExitOrder,
    advance_pending_entry_order,
    advance_pending_exit_order,
    create_pending_entry_order,
    create_pending_exit_order,
    assert_terminal_exit_open_available,
)
from ati_shared_sdk.common.prop_evaluation import (
    AccountRuleState,
    historical_account_limit_fill,
    historical_position_equity_observation,
)
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from .daily_clock import daily_clock_for_request, opening_view, bind_daily_signal, require_daily_execution_capabilities
from .feature_observation import persist_feature_observation
from .state import _OpenPosition, _ReplaySession
from .signals import record_historical_signal_batch
from .ee_context_copy import clone_ee_context
from .contracts import HistoricalReplayPolicies
from .entry_geometry import bind_closed_entry_signal, entry_geometry_rejection, update_opening_range_atr
from .minute_matching import MinuteMatching
from ati_shared_sdk.common.strategy_execution import (
    opening_range_protection_for_request, validate_strategy_entry_geometry_ee,
)
from .execution_feedback import bind_execution_feedback
from .event_trace import emit_trace, trace_signal_batch, trace_source_key
from ati_shared_sdk.common.execution_feedback import execution_feedback_ref_from_signal
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.cash_session import next_cash_close_after_entry
from zoneinfo import ZoneInfo

HISTORICAL_REPLAY_VERSION = "shared-historical-replay.v2-whole-futures-contracts"
_BACKTEST_MARKET_ZONE = ZoneInfo("America/New_York")
CASH_SESSION_EXIT = "next_cash_session_close"


def evaluate_exit_batch(ee_spec, context, market, signals):
    """Advance EE once, ranking alternative producers against the same position."""
    selected_context = clone_ee_context(context)
    selected = evaluate_ee(ee_spec, selected_context, market)
    selected_signal = None
    terminal = {"EXIT_POSITION", "PARTIAL_EXIT", "FREEZE_EE"}
    selected_rank = (selected.action.type in terminal, selected.source.priority)
    for signal in signals:
        symbol = str(signal.get("symbol") or "").strip().upper()
        if symbol and symbol != context.position.symbol.strip().upper():
            continue
        action, side = ee_signal_context_from_action(signal.get("action"), signal.get("side"))
        if action is None:
            continue
        candidate_context = clone_ee_context(context)
        candidate = evaluate_ee(
            ee_spec,
            candidate_context,
            market.model_copy(
                update={
                    "signal_action": action,
                    "signal_side": side,
                    "signal_route_key": signal.get("routeKey"),
                    "signal_route_episode_id": signal.get("routeEpisodeId"),
                }
            ),
        )
        rank = (candidate.action.type in terminal, candidate.source.priority)
        if rank > selected_rank:
            selected, selected_context, selected_signal = candidate, candidate_context, signal
            selected_rank = rank
    return selected, selected_context, selected_signal


# Scheduling cadence is independent of database progress persistence. Keep all
# workflow callbacks and replay state on their owning event loop.
_REPLAY_COOPERATIVE_SECONDS = 0.05


async def _cooperate_replay(last_yield: float) -> float:
    now = time.monotonic()
    if now - last_yield >= _REPLAY_COOPERATIVE_SECONDS:
        await asyncio.sleep(0)
        return time.monotonic()
    return last_yield


def _advance_lot_open(
    self, *, state, request, session, position, pending_order, pending_exit_order,
    bar, index, current_time, cash, point_value, ee_spec, ee_atr_values,
    session_policy, market_close_rule, observer, entry_day_timezone,
    risk_spec, portfolio_positions=None, on_fill=None, opening_range=False,
):
    """One lot's opening fills; all lots use the same native cash/fee owner."""
    if position is not None:
        forced = session_policy.liquidation(
            request.execution,
            bar,
            request.timeframe,
            position.entry_time,
            symbol=position.symbol,
        )
        if forced is not None and session_policy.is_bar_open_liquidation(forced, bar):
            self._update_excursion(position, float(forced["price"]))
            position, cash = self._close_position(
                state=state,
                position=position,
                bar=bar,
                price=float(forced["price"]),
                cash=cash,
                point_value=point_value,
                reason=forced.get("reason", "market_close_protection"),
                ee_rule_id=forced.get("ruleId", "market_close_protection.default"),
                exit_time=forced["timestamp"],
            )
            if state.trades and forced.get("reason") == "no_overnight_positions":
                state.trades[-1].risk_trigger = session_policy.liquidation_evidence(forced)
            if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                observer.pending_terminal(pending_order, current_time)
            pending_order = None
            pending_exit_order = None
    if opening_range and position is not None:
        self._update_excursion(position, float(bar["open"]))
        position, cash = self._close_if_stop_or_target_hit(
            state=state, position=position, bar=bar, cash=cash, point_value=point_value, at_open=True,
        )
    if (getattr(request.execution, "cashSessionHold", None) and position is not None and pending_exit_order is None
            and (deadline := next_cash_close_after_entry(position.entry_time)) is not None and current_time >= deadline):
        # A missing closing bar supplies no decision or fill. Use the first
        # observed open at or after the already contracted calendar boundary.
        self._update_excursion(position, float(bar["open"]))
        position, cash = self._apply_exit_fill(state=state, position=position, bar=bar,
            fill_price=float(bar["open"]), fill_quantity=position.quantity, cash=cash, point_value=point_value,
            reason=CASH_SESSION_EXIT, ee_rule_id=None, exit_time=current_time)
    completed_exit_id = None
    if pending_exit_order is not None:
        pending_exit_order, lifecycle_event = advance_pending_exit_order(
            pending_exit_order,
            bar,
            bar_index=session.processed_bars + index,
        )
        if (
            lifecycle_event is not None
            and lifecycle_event.state in {"PARTIALLY_FILLED", "FILLED"}
            and lifecycle_event.price is not None
            and position is not None
        ):
            fill_quantity = float(lifecycle_event.trace.get("fillQuantity") or 0.0)
            position, cash = self._apply_exit_fill(
                state=state,
                position=position,
                bar=bar,
                fill_price=lifecycle_event.price,
                fill_quantity=fill_quantity,
                cash=cash,
                point_value=point_value,
                reason=str(pending_exit_order.signal.get("reason") or "strategy_exit"),
                ee_rule_id=(
                    str(pending_exit_order.signal.get("eeRuleId"))
                    if pending_exit_order.signal.get("eeRuleId")
                    else None
                ),
                exit_signal=pending_exit_order.signal,
            )
            if lifecycle_event.state == "FILLED" and position is None:
                completed_exit_id = pending_exit_order.order_id
        if pending_exit_order.state not in {"PENDING_ORDER", "PARTIALLY_FILLED"}:
            pending_exit_order = None
    if pending_order is not None:
        required_exit_id = (pending_order.signal.get("_historicalReentryAfterExitId")
                            if getattr(request.execution.fill_model, "sameOpenReentry", False) else None)
        if required_exit_id is not None and pending_exit_order is not None and pending_exit_order.order_id == required_exit_id:
            return position, cash, pending_order, pending_exit_order
        pair_failed = required_exit_id is not None and completed_exit_id != required_exit_id
        if pair_failed or not session_policy.pending_entry_allowed(
            request.execution,
            pending_order.created_at,
            current_time,
            request.timeframe,
            symbol=pending_order.symbol,
            order_type=pending_order.order_type,
        ) or self._market_close_entry_blocked(
            market_close_rule,
            current_time,
            symbol=str(pending_order.symbol or request.symbols[0]).strip().upper(),
        ):
            state.markers.append(
                {
                    "time": current_time.isoformat(),
                    "position": "aboveBar",
                    "color": "#dc2626",
                    "shape": "square",
                    "text": ("Pending entry cancelled: paired exit did not fill" if pair_failed
                             else "Pending entry cancelled: session deadline"),
                }
            )
            session.filled_entry_budget.release(pending_order.order_id)
            if session.source_session_entry_budget is not None:
                session.source_session_entry_budget.release(pending_order.order_id)
            if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                observer.pending_terminal(pending_order, current_time)
            pending_order = None
        else:
            pending_risk = self._evaluate_pending_order_risk(
                risk_spec,
                pending_order,
                bar,
                bar_index=session.processed_bars + index,
            )
            applied_entry = False
            def pre_fill_check(pending, observed):
                # An observed-next-open signal cannot know its future fill day.
                # Recheck source capacity before any fill/fee at the real quote.
                source_limit = getattr(request.execution, "strategyEntryCountLimit", None)
                if (source_limit is not None and
                        _next_open_clock(pending.signal, pending.created_at)[0] == "next_observed_open.v1"):
                    budget = session.filled_entry_budget
                    budget.timezone_name = source_limit.timezone
                    if not budget.has_capacity(observed["timestamp"],
                            limit=source_limit.maxFilledEntriesPerTradingDay,
                            exclude_order_id=pending.order_id):
                        return {"reason": "strategy_filled_entry_count_limit"}
                ledger = session.source_session_entry_budget
                if ledger is not None:
                    if pending.order_type != "MKT":
                        raise ValueError("source session limit v1 requires market next-open entries")
                    if not ledger.has_capacity(observed["timestamp"], exclude_order_id=pending.order_id):
                        return {"reason": "strategy_session_entry_limit"}
                if getattr(request.execution, "strategyEntryGeometry", None) is not None:
                    return entry_geometry_rejection(self, request.execution, pending, observed,
                        ee_spec, symbol=request.symbols[0])
                return None
            pending_order, lifecycle_event = advance_pending_entry_order(
                pending_order,
                bar,
                bar_index=session.processed_bars + index,
                risk_decisions=pending_risk,
                pre_fill_check=pre_fill_check if (session.source_session_entry_budget is not None
                    or getattr(request.execution, "strategyEntryGeometry", None) is not None
                    or getattr(request.execution, "strategyEntryCountLimit", None) is not None) else None,
                entry_price_bounds=getattr(request.execution, "strategyEntryPriceBounds", None),
            )
            if (
                lifecycle_event is not None
                and lifecycle_event.state == "FILLED"
                and lifecycle_event.price is not None
            ):
                feedback_ref = (
                    execution_feedback_ref_from_signal(pending_order.signal)
                    if session.execution_feedback is not None else None
                )
                previous_position = position
                position, cash = self._apply_signal(
                    state=state,
                    signal=pending_order.signal,
                    bar=bar,
                    bar_index=session.processed_bars + index,
                    fill_price=lifecycle_event.price,
                    cash=cash,
                    position=position,
                    ee_spec=ee_spec,
                    ee_atr=(session.previous_bar_ee_atr
                        if index == 0 and request.execution.fill_model.type == "next_bar_open"
                        else self._entry_ee_atr(
                            ee_atr_values, index, request.execution.fill_model.type,
                        )),
                    point_value=point_value,
                    **({"portfolio_positions": portfolio_positions()} if portfolio_positions is not None else {}),
                )
                applied_entry = position is not None and position is not previous_position and position.quantity > 0
                if applied_entry:
                    position.entry_order['nativeOrderId'] = pending_order.order_id
                    position.entry_order['sourceSignalKey'] = trace_source_key(pending_order.signal)
                    from .causal_entry_observation import observe_native_entry
                    observe_native_entry(position, pending_order.signal, pending_order.order_id)
                    if on_fill is not None:
                        on_fill(pending_order, position)
                    emit_trace('FILL', timestamp=position.entry_time, source_key=trace_source_key(pending_order.signal),
                        orderId=pending_order.order_id, quantity=position.quantity, price=position.entry_price)

                if (session.execution_feedback is not None and position is not None
                        and position is not previous_position and position.quantity > 0):
                    # Lifecycle FILLED can still be rejected by final sizing,
                    # frozen limits or stop validation inside _apply_signal.
                    session.execution_feedback.record_applied_entry(
                        pending_order.order_id, feedback_ref, position.quantity,
                        position.entry_time, symbol=position.symbol, side=position.side.lower(),
                    )
                    position.entry_order["executionFeedbackRef"] = feedback_ref
                if position is not None and position.quantity > 0:
                    budget = session.filled_entry_budget
                    budget.timezone_name = entry_day_timezone(position.symbol)
                    budget.record_fill(
                        pending_order.order_id, position.entry_time, quantity=position.quantity
                    )
                    if session.source_session_entry_budget is not None and position is not previous_position:
                        session.source_session_entry_budget.record_fill(
                            pending_order.order_id, position.entry_time, quantity=position.quantity)
                    session.risk_trade_count_by_day = budget.counts()
                if position is not None and position.entry_order.get("entryProtectionExit"):
                    # Only the fixed-reference TP entry contract installs
                    # this marker. Record the real fill first, then exit at
                    # that fill before observing any execution-bar range.
                    position, cash = self._close_if_stop_or_target_hit(
                        state=state, position=position, bar=bar,
                        cash=cash, point_value=point_value,
                    )
            if pending_order.state != "PENDING_ORDER":
                if (lifecycle_event is not None
                        and lifecycle_event.reason.startswith("strategy_entry_geometry_")):
                    projection = getattr(self, "orders_by_source", {}).get(pending_order.signal.get("sourceSignalKey"))
                    if projection is not None:
                        projection["historicalExecution"] = {
                            "state": "REJECTED", "reason": lifecycle_event.reason,
                            "entryGeometry": lifecycle_event.trace,
                        }
                emit_trace('ORDER_TERMINAL', timestamp=current_time,
                    source_key=trace_source_key(pending_order.signal), orderId=pending_order.order_id,
                    lifecycleState=pending_order.state, appliedEntry=applied_entry,
                    reason=(lifecycle_event.reason if lifecycle_event is not None else None),
                    **({"entryGeometry": lifecycle_event.trace} if lifecycle_event is not None
                       and lifecycle_event.reason.startswith("strategy_entry_geometry_") else {}))
                session.filled_entry_budget.release(pending_order.order_id)
                if session.source_session_entry_budget is not None:
                    session.source_session_entry_budget.release(pending_order.order_id)
                if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                    observer.pending_terminal(pending_order, current_time)
                pending_order = None
    return position, cash, pending_order, pending_exit_order


def _advance_lot_protection(
    self, *, state, position, pending_order, pending_exit_order, bar, timeframe,
    cash, point_value, session_policy, market_close_rule, observer, current_time, minute_matching=False,
):
    """Apply standing orders and the session exit to one observed bar."""
    if position is not None:
        self._update_excursion(position, float(bar["open"] if minute_matching else bar["close"]))
        market_close_exit = self._historical_market_close_exit(
            market_close_rule,
            bar,
            timeframe,
            symbol=position.symbol,
        )
        liquidation = session_policy.liquidation

        frozen_close = liquidation(
            state.request.execution,
            bar,
            timeframe,
            position.entry_time,
            symbol=position.symbol,
        )
        if frozen_close is not None and (
            market_close_exit is None
            or frozen_close["timestamp"] < market_close_exit["timestamp"]
        ):
            market_close_exit = frozen_close
        if minute_matching and (market_close_exit is None
                or not session_policy.is_bar_open_liquidation(market_close_exit, bar)):
            # The opening print is ordered before either minute extreme.
            position, cash = self._close_if_stop_or_target_hit(
                state=state, position=position, bar=bar, cash=cash, point_value=point_value, at_open=True,
            )
        if (
            position is not None and market_close_exit is not None
            and (minute_matching or market_close_exit.get("reason") == "no_overnight_positions")
            and not session_policy.is_bar_open_liquidation(market_close_exit, bar)
        ):
            # A protective fill observable within the completed bar
            # precedes the close-price session liquidation.
            position, cash = self._close_if_stop_or_target_hit(
                state=state, position=position, bar=bar, cash=cash, point_value=point_value
            )
        if position is not None and market_close_exit is not None:
            position, cash = self._close_position(
                state=state,
                position=position,
                bar=bar,
                price=float(market_close_exit["price"]),
                cash=cash,
                point_value=point_value,
                reason=market_close_exit.get("reason", "market_close_protection"),
                ee_rule_id=market_close_exit.get("ruleId", "market_close_protection.default"),
                exit_time=market_close_exit["timestamp"],
            )
            if state.trades and market_close_exit.get("reason") == "no_overnight_positions":
                state.trades[-1].risk_trigger = session_policy.liquidation_evidence(
                    market_close_exit
                )
            if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                observer.pending_terminal(pending_order, current_time)
            pending_order = None
            pending_exit_order = None
        elif position is not None:
            position, cash = self._close_if_stop_or_target_hit(
                state=state,
                position=position,
                bar=bar,
                cash=cash,
                point_value=point_value,
            )
        if minute_matching and position is not None:
            self._update_excursion(position, float(bar["close"]))
    return position, cash, pending_order, pending_exit_order


def _advance_lot_exits(
    self, *, state, request, session, position, pending_order, pending_exit_order,
    bar, index, cash, point_value, signal, raw_signal, ee_spec, ee_atr_values,
    session_policy, market_close_rule, risk_spec, order_spec, observer, current_time,
    minute_matching=False, opening_range=None, opening_range_atr=None,
):
    """Apply protection, position Risk and Exit Engine decisions."""
    if not minute_matching:
        position, cash, pending_order, pending_exit_order = _advance_lot_protection(
            self, state=state, position=position, pending_order=pending_order, pending_exit_order=pending_exit_order,
            bar=bar, timeframe=request.timeframe, cash=cash, point_value=point_value,
            session_policy=session_policy, market_close_rule=market_close_rule, observer=observer,
            current_time=current_time, minute_matching=opening_range is not None,
        )
    if position is not None:
        position_risk = self._position_risk_exit_decision(
            risk_spec,
            position=position,
            bar=bar,
            point_value=point_value,
            timeframe=request.timeframe,
        )
        if position_risk is not None:
            rule_id = str(
                position_risk.get("ruleId") or position_risk.get("type") or "strategy_risk"
            )
            position, cash = self._close_position(
                state=state,
                position=position,
                bar=bar,
                price=float(bar["close"]),
                cash=cash,
                point_value=point_value,
                reason=str(
                    position_risk.get("reason") or "strategy position risk limit breached"
                ),
                ee_rule_id=rule_id,
                exit_time=self._bar_close_timestamp(bar, request.timeframe),
            )
            if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                observer.pending_terminal(pending_order, current_time)
            pending_order = None
            pending_exit_order = None
    if position is not None and opening_range is not None:
        from .prices import _on_grid, execution_price_increment

        close = float(bar["close"])
        direction = 1 if position.side == "LONG" else -1
        if (position.opening_range_trail_active or
                (close - position.entry_price) * direction >= opening_range.activationProfitPoints):
            position.opening_range_trail_active = True
            distance = (opening_range_atr * opening_range.atrMultiple
                        if opening_range_atr is not None else None)
            anchor = close - direction * distance if distance is not None and math.isfinite(distance) else position.entry_price
            price = _on_grid(anchor, execution_price_increment(position.symbol), up=position.side == "SHORT")
            stop = max((price, position.entry_price, position.stop_loss), key=lambda value: value * direction)
            if stop != position.stop_loss:
                position.stop_loss = stop
                emit_trace("EE_DECISION", timestamp=self._bar_close_timestamp(bar, request.timeframe),
                    action="MOVE_STOP", ruleId="opening_range_protection.atr_trail", price=stop,
                    source_key=position.entry_order.get("sourceSignalKey"))
    elif position is not None:
        if ee_spec is not None and position.ee_context is not None:
            bar_close_time = self._bar_close_timestamp(bar, request.timeframe)
            signal_action, signal_side = ee_signal_context_from_action(
                signal.get("action") if isinstance(signal, Mapping) else None,
                signal.get("side") if isinstance(signal, Mapping) else None,
            )
            position.ee_context.state_metrics.holding_bars += 1
            position.ee_context.state_metrics.holding_seconds = int(
                max((bar_close_time - position.entry_time).total_seconds(), 0.0)
            )
            ee_timeframe = (
                ee_spec.strategy_ee_spec.runtime.timeframe
                if ee_spec.strategy_ee_spec is not None
                else None
            )
            decision, position.ee_context, exit_signal = evaluate_exit_batch(
                ee_spec,
                position.ee_context,
                EEMarketSnapshot(
                    price=float(bar["close"]),
                    **ee_completed_bar_fields(bar),
                    timestamp=bar_close_time.isoformat(),
                    timeframe=ee_timeframe,
                    atr=ee_atr_values[index] if ee_atr_values is not None else None,
                    barIndex=session.processed_bars + index,
                    isBarClose=True,
                    confirmedTimeframes=[ee_timeframe] if ee_timeframe else [],
                ),
                raw_signal.get("_backtestCandidates", [raw_signal])
                if isinstance(raw_signal, Mapping)
                else [],
            )
            emit_trace('EE_DECISION', timestamp=bar_close_time, source_key=position.entry_order.get('sourceSignalKey'),
                action=decision.action.type, ruleId=decision.source.rule_id)
            signal = exit_signal
            if observer is not None:
                observer.exit_checks += 1
            action = decision.action.type
            exit_quantity = (
                self._ee_exit_quantity(
                    position.quantity,
                    action=action,
                    quantity=decision.action.quantity,
                    close_percent=decision.action.close_percent,
                    symbol=position.symbol,
                ) if action in {"EXIT_POSITION", "PARTIAL_EXIT"} else 0.0
            )
            # A percentage below one futures contract cannot produce a
            # zero-sized order, execution plan or fractional fill.
            if action in {"EXIT_POSITION", "PARTIAL_EXIT"} and exit_quantity > 0:
                target_price = float(decision.action.target_price or bar["close"])
                order_runner_fill_price, order_runner_plan = (
                    self._resolve_order_runner_backtest_fill(
                        order_spec=order_spec,
                        signal={
                            **dict(signal or {}),
                            "symbol": position.symbol,
                            "action": "SELL" if position.side == "LONG" else "BUY",
                            "positionSide": position.side,
                            "quantity": exit_quantity,
                            "targetStopPrice": target_price,
                            "triggerPrice": float(bar["close"]),
                            "reason": decision.action.reason,
                        },
                        quantity=exit_quantity,
                        price=float(bar["close"]),
                        bar=bar,
                    )
                )
                # EXIT_POSITION/PARTIAL_EXIT are market decisions. A
                # theoretical EE threshold is not a retroactive fill.
                close_price = float(bar["close"])
                can_close_position = True
                if order_runner_plan is not None:
                    if order_runner_fill_price is not None:
                        close_price = order_runner_fill_price
                    else:
                        # A rejected protective exit must not skip the remainder of this bar.
                        # Doing so strands the position and corrupts chart/progress/PnL state.
                        can_close_position = False
                if can_close_position:
                    if request.execution.fill_model.type == "next_bar_open":
                        if pending_exit_order is None:
                            pending_exit_order, _ = create_pending_exit_order(
                                {
                                    "symbol": position.symbol,
                                    "side": position.side,
                                    "quantity": position.quantity,
                                    "ownerRouteKey": position.owner_route_key,
                                    "entryRouteEpisodeId": position.entry_route_episode_id,
                                },
                                bind_daily_signal({
                                    **dict(signal or {}),
                                    "symbol": position.symbol,
                                    "action": "SELL" if position.side == "LONG" else "BUY",
                                    "intent": "EXIT",
                                    "quantity": exit_quantity,
                                    "reason": decision.action.reason,
                                    "eeRuleId": decision.source.rule_id,
                                    **({"strategyIntentId": f"lot-exit:{position.entry_order['nativeLotId']}:{session.processed_bars + index}:{decision.source.rule_id}"}
                                       if position.entry_order.get("nativeLotId") else {}),
                                }, bar, require_expected=True),
                                order_spec={"defaults": {"orderType": "MKT"}},
                                bar_index=session.processed_bars + index,
                                timestamp=bar_close_time,
                                quantity=exit_quantity,
                                next_open_schedule=getattr(request.execution, "strategyNextOpenSchedule", None),
                            )
                            binding = pending_exit_order.signal.get("metadata", {}).get("nextOpenScheduleBinding")
                            if binding is not None:
                                emit_trace("NEXT_OPEN_SCHEDULE", timestamp=bar_close_time,
                                    orderId=pending_exit_order.order_id, intent="EXIT", **binding)
                    else:
                        position, cash = self._apply_exit_fill(
                            state=state,
                            position=position,
                            bar=bar,
                            fill_price=close_price,
                            fill_quantity=exit_quantity,
                            cash=cash,
                            point_value=point_value,
                            reason=decision.action.reason,
                            ee_rule_id=decision.source.rule_id,
                            order_runner_plan=order_runner_plan,
                            exit_time=bar_close_time,
                            exit_signal=signal,
                        )
            elif action in {"PLACE_STOP", "MOVE_STOP", "PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
                if decision.action.target_price is not None:
                    if action in {"PLACE_STOP", "MOVE_STOP"}:
                        position.stop_loss = float(decision.action.target_price)
                    elif action in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
                        position.take_profit = float(decision.action.target_price)
    if (getattr(request.execution, "cashSessionHold", None) and position is not None and pending_exit_order is None
            and (deadline := next_cash_close_after_entry(position.entry_time)) == self._bar_close_timestamp(bar, request.timeframe)):
        pending_exit_order, _ = create_pending_exit_order(
            {"symbol": position.symbol, "side": position.side, "quantity": position.quantity},
            {"reason": CASH_SESSION_EXIT, "metadata": {"nextBarOpenContract": "next_observed_open.v1",
                "expectedNextBarOpenEpoch": deadline.timestamp()}},
            order_spec={"defaults": {"orderType": "MKT"}}, bar_index=session.processed_bars + index,
            timestamp=deadline, quantity=position.quantity,
        )
    return position, cash, pending_order, pending_exit_order, signal


async def _advance_entry(
    self, *, state, request, session, signal, position, pending_order, pending_exit_order,
    bar, index, current_time, cash, point_value, ee_spec, ee_atr_values,
    session_policy, market_close_rule, risk_spec, entry_order_spec, observer,
    entry_day_timezone, source_entry_limit, entry_count_limit, risk_entry_limit, account_rules_allow_entry,
    portfolio_positions=None, on_reserve=None, on_fill=None,
):
    """Canonical entry admission/order/fill phase used by every holding policy."""
    account_risk_bar = None
    cash_session_hold = getattr(request.execution, "cashSessionHold", None)
    if cash_session_hold and signal is not None and self._is_entry_signal(signal):
        close_time = self._bar_close_timestamp(bar, request.timeframe)
        deadline = next_cash_close_after_entry(close_time)
        if deadline is None or deadline >= request.end_time:
            return position, cash, pending_order, pending_exit_order, account_risk_bar
        if str(signal.get("orderType") or "MKT").upper() not in {"MKT", "MARKET"}:
            raise ValueError("cash_session_hold_requires_market_entry")
        signal = {**signal, "metadata": {**(signal.get("metadata") or {}),
            "nextBarOpenContract": "exact_next_open.v1", "expectedNextBarOpenEpoch": close_time.timestamp()}}
    if "_dailyClock" in bar:
        current_time = bar["end"]
        signal = bind_daily_signal(signal, bar, require_expected=self._is_entry_signal(signal))
        if signal is not None and str(signal.get("orderType") or "MKT").upper() not in {"MKT", "MARKET"}:
            raise ValueError("daily_clock_only_market_next_open_supported")
    if (signal is not None and self._is_entry_signal(signal)
            and getattr(request.execution, "strategyNextOpenSchedule", None) is not None):
        signal = request.execution.strategyNextOpenSchedule.bind(signal,
            created_at=current_time, symbol=str(signal.get("symbol") or request.symbols[0]))
        binding = signal.get("metadata", {}).get("nextOpenScheduleBinding")
        if binding is not None:
            emit_trace("NEXT_OPEN_SCHEDULE", timestamp=self._bar_close_timestamp(bar, request.timeframe),
                source_key=trace_source_key(signal), intent="ENTRY", **binding)
    paired_exit = (getattr(request.execution.fill_model, "sameOpenReentry", False)
        and self._is_entry_signal(signal) and position is not None and pending_exit_order is not None
        and pending_exit_order.created_bar_index == session.processed_bars + index
        and pending_exit_order.order_type == "MKT" and pending_exit_order.remaining_quantity == position.quantity
        and pending_exit_order.symbol == str(signal.get("symbol") or request.symbols[0]).strip().upper()
        and str(signal.get("orderType") or "MKT").upper() in {"MKT", "MARKET"}
        and (_next_open_clock(signal, current_time) == _next_open_clock(pending_exit_order.signal, pending_exit_order.created_at)
             or (cash_session_hold and pending_exit_order.signal.get("reason") == CASH_SESSION_EXIT
                 and _exact_next_open_epoch(signal, current_time) ==
                 _next_open_clock(pending_exit_order.signal, pending_exit_order.created_at)[1])))
    entry_position_clear = paired_exit or (position is None and pending_exit_order is None)
    observed_entry = (signal is not None and self._is_entry_signal(signal)
        and request.execution.fill_model.type == "next_bar_open"
        and _next_open_clock(signal, current_time)[0] == "next_observed_open.v1")
    session_count_allows_entry = True
    source_count_allows_entry = True
    source_count_time = current_time
    if source_entry_limit is not None and signal is not None and self._is_entry_signal(signal) and not observed_entry:
        source_count_time = (source_entry_limit.next_open_time(signal, current_time)
            if request.execution.fill_model.type == "next_bar_open"
            else self._bar_close_timestamp(bar, request.timeframe))
        session.filled_entry_budget.timezone_name = source_entry_limit.timezone
        source_count_allows_entry = session.filled_entry_budget.has_capacity(
            source_count_time, limit=source_entry_limit.maxFilledEntriesPerTradingDay)
    if session.source_session_entry_budget is not None and signal is not None and self._is_entry_signal(signal) and not observed_entry:
        policy = request.execution.strategySessionEntryLimit
        if str(signal.get("orderType") or "MKT").upper() not in {"MKT", "MARKET"}:
            raise ValueError("source session limit v1 requires market next-open entries")
        session_count_time = (policy.next_open_time(signal, current_time)
            if request.execution.fill_model.type == "next_bar_open"
            else self._bar_close_timestamp(bar, request.timeframe))
        session_count_allows_entry = session.source_session_entry_budget.has_capacity(session_count_time)
    if signal is not None and self._is_entry_signal(signal):
        emit_trace('OPPORTUNITY', timestamp=self._bar_close_timestamp(bar, request.timeframe),
            source_key=trace_source_key(signal), positionOpen=position is not None,
            pendingEntry=pending_order is not None, pendingExit=pending_exit_order is not None,
            accountAllowed=account_rules_allow_entry)
    session_allows_entry = False
    if (signal is not None and self._is_entry_signal(signal)
            and entry_position_clear and pending_order is None
            and account_rules_allow_entry and source_count_allows_entry and session_count_allows_entry):
        symbol = str(signal.get("symbol") or request.symbols[0])
        expected = (_exact_next_open_epoch(signal, current_time)
            if request.execution.fill_model.type == "next_bar_open"
            and str(signal.get("orderType") or "MKT").upper() in {"MKT", "MARKET"}
            and "_dailyClock" not in bar else None)
        if expected is not None:
            # A declared next-open may follow a matching pause. Admit against
            # that exact clock, not the prior bar's temporarily closed edge.
            # This does not read a future bar/price or alter the fill contract;
            # pending_entry_allowed preserves session identity and all cutoffs,
            # and the lifecycle rechecks the actual observed timestamp.
            session_allows_entry = session_policy.pending_entry_allowed(
                request.execution, current_time, datetime.fromtimestamp(expected, UTC),
                request.timeframe, symbol=symbol, order_type="MKT")
        else:
            session_allows_entry = session_policy.entry_time(
                request.execution, current_time, request.timeframe,
                at_close="_dailyClock" not in bar, symbol=symbol) is not None
    can_enter = (
        signal is not None
        and self._is_entry_signal(signal)
        and entry_position_clear
        and pending_order is None
        and account_rules_allow_entry
        and source_count_allows_entry
        and session_count_allows_entry
        and session_allows_entry
        and not self._market_close_entry_blocked(
            market_close_rule,
            signal.get("timestamp") or current_time,
            symbol=str(signal.get("symbol") or request.symbols[0]).strip().upper(),
        )
        and self._entry_risk_allows(
            risk_spec,
            signal,
            request,
            session,
            exit_engine_spec=ee_spec,
            entry_atr=ee_atr_values[index] if ee_atr_values is not None else None,
            entry_cash=cash,
            **({"portfolio_positions": portfolio_positions()} if portfolio_positions is not None else {}),
            last_realized_loss_at=next(
                (trade.exit_time for trade in reversed(state.trades) if trade.pnl < 0),
                None,
            ),
        )
    )
    if observer is not None and getattr(observer, "account_recorder", None) is not None and self._is_entry_signal(signal):
        if position is not None and not paired_exit:
            reason = "position_already_open"
        elif pending_order is not None or (pending_exit_order is not None and not paired_exit):
            reason = "pending_order"
        elif not account_rules_allow_entry:
            reason = "account_risk_locked"
        elif not session_count_allows_entry:
            reason = "strategy_session_entry_limit"
        elif not source_count_allows_entry:
            reason = "strategy_filled_entry_count_limit"
        elif not session_allows_entry:
            reason = "session_entry_blocked"
        elif self._market_close_entry_blocked(market_close_rule, signal.get("timestamp") or current_time,
                symbol=str(signal.get("symbol") or request.symbols[0]).strip().upper()):
            reason = "market_close_entry_blocked"
        else:
            reason = "risk_blocked"
        observer.entry_gate(signal, allowed=can_enter, reason=reason, position=position,
            pending=pending_order, event_time=self._bar_close_timestamp(bar, request.timeframe))
    if (not source_count_allows_entry and signal is not None and self._is_entry_signal(signal)):
        emit_trace('STRATEGY_ENTRY_LIMIT', timestamp=current_time, source_key=trace_source_key(signal),
            reason="strategy_filled_entry_count_limit",
            maxFilledEntriesPerTradingDay=source_entry_limit.maxFilledEntriesPerTradingDay)
    if not session_count_allows_entry and signal is not None and self._is_entry_signal(signal):
        emit_trace('STRATEGY_SESSION_ENTRY_LIMIT', timestamp=current_time, source_key=trace_source_key(signal),
            reason="strategy_session_entry_limit", maxFilledEntriesPerSession=policy.maxFilledEntriesPerSession)
    admit = getattr(self, "_admit_historical_entry", None)
    if can_enter and (admit is None or await admit(signal, bar, session)):
        if session.execution_feedback is not None:
            # Freeze a valid ref before the entry intent is created.
            execution_feedback_ref_from_signal(signal)
        pending_order, _ = create_pending_entry_order(
            deepcopy(signal) if getattr(request.execution, "strategyEntryGeometry", None) is not None else signal,
            order_spec=entry_order_spec,
            bar_index=session.processed_bars + index,
            timestamp=current_time,
            entry_price_bounds=getattr(request.execution, "strategyEntryPriceBounds", None),
        )
        if paired_exit and pending_order is not None:
            if pending_order.order_type == "MKT":
                pending_order.signal["_historicalReentryAfterExitId"] = pending_exit_order.order_id
            else:
                pending_order = None
        if pending_order is not None and on_reserve is not None:
            if not on_reserve(pending_order):
                pending_order = None
        if pending_order is not None:
            budget = session.filled_entry_budget
            budget.timezone_name = entry_day_timezone(pending_order.symbol)
            # The future day/session is unknown. Keep the order reservation,
            # but defer the source daily/session capacity decision to real open.
            reserved = budget.reserve(pending_order.order_id, source_count_time,
                limit=risk_entry_limit if observed_entry and source_entry_limit is not None else entry_count_limit)
            if reserved and session.source_session_entry_budget is not None and not observed_entry:
                try:
                    reserved = session.source_session_entry_budget.reserve(pending_order.order_id, session_count_time)
                except Exception:
                    budget.release(pending_order.order_id)
                    raise
                if not reserved:
                    budget.release(pending_order.order_id)
            if reserved:
                emit_trace('ORDER', timestamp=current_time, source_key=trace_source_key(signal),
                    orderId=pending_order.order_id, state='SUBMITTED', quantity=pending_order.quantity)
                self._record_entry_risk_state(signal, request, session)
                if observer is not None and getattr(observer, "account_recorder", None) is not None:
                    observer.pending_submitted(pending_order, current_time)
            else:
                if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                    observer.pending_terminal(pending_order, current_time)
                pending_order = None
        # A market order with bar_close fills at this observed close,
        # not as an implicit limit waiting for a later price touch.
        # Explicit limit signals and next_bar_open retain their pending lifecycle.
        if (pending_order is not None and pending_order.order_type == "MKT"
                and request.execution.fill_model.type == "bar_close"
                and str(pending_order.signal.get("orderType") or "MKT").upper() in {"MKT", "MARKET"}):
            close_price = float(bar["close"])
            pending_risk = self._evaluate_pending_order_risk(
                risk_spec, pending_order, bar,
                bar_index=session.processed_bars + index,
            )
            blocked = any(str(item.get("action") or "").upper() in {
                "REJECT", "REJECT_ORDER", "REJECT_PENDING_ORDER", "CANCEL_PENDING_ORDER"
            } for item in pending_risk)
            if not blocked:
                feedback_ref = (
                    execution_feedback_ref_from_signal(pending_order.signal)
                    if session.execution_feedback is not None else None
                )
                previous_position = position
                position, cash = self._apply_signal(
                    state=state,
                    signal=pending_order.signal,
                    bar=bar,
                    bar_index=session.processed_bars + index,
                    fill_price=close_price,
                    cash=cash,
                    position=position,
                    ee_spec=ee_spec,
                    ee_atr=self._entry_ee_atr(ee_atr_values, index, "bar_close"),
                    point_value=point_value,
                    **({"portfolio_positions": portfolio_positions()} if portfolio_positions is not None else {}),
                )
                pending_order.state = "FILLED" if position is not None and position is not previous_position else "REJECTED"
                if position is not None and position is not previous_position and position.quantity > 0:
                    if session.source_execution is not None:
                        fee = session.source_execution.fee_per_side * position.quantity
                        cash -= fee
                        position.entry_order["sourceEntryCommissionPaid"] = fee
                    position.entry_order['nativeOrderId'] = pending_order.order_id
                    position.entry_order['sourceSignalKey'] = trace_source_key(pending_order.signal)
                    from .causal_entry_observation import observe_native_entry
                    observe_native_entry(position, pending_order.signal, pending_order.order_id)
                    if on_fill is not None:
                        on_fill(pending_order, position)
                    emit_trace('FILL', timestamp=position.entry_time, source_key=trace_source_key(pending_order.signal),
                        orderId=pending_order.order_id, quantity=position.quantity, price=position.entry_price)

                if (session.execution_feedback is not None and position is not None
                        and position is not previous_position and position.quantity > 0):
                    # Lifecycle FILLED can still be rejected by final sizing,
                    # frozen limits or stop validation inside _apply_signal.
                    session.execution_feedback.record_applied_entry(
                        pending_order.order_id, feedback_ref, position.quantity,
                        position.entry_time, symbol=position.symbol, side=position.side.lower(),
                    )
                    position.entry_order["executionFeedbackRef"] = feedback_ref
                if position is not None and position is not previous_position and position.quantity > 0:
                    budget = session.filled_entry_budget
                    budget.timezone_name = entry_day_timezone(position.symbol)
                    budget.record_fill(
                        pending_order.order_id, position.entry_time, quantity=position.quantity
                    )
                    if session.source_session_entry_budget is not None and position is not previous_position:
                        session.source_session_entry_budget.record_fill(
                            pending_order.order_id, position.entry_time, quantity=position.quantity)
                    session.risk_trade_count_by_day = budget.counts()
                if position is not None and position.entry_order.get("entryProtectionExit"):
                    # Only the fixed-reference TP entry contract installs
                    # this marker. Record the real fill first, then exit at
                    # that fill before observing any execution-bar range.
                    position, cash = self._close_if_stop_or_target_hit(
                        state=state, position=position, bar=bar,
                        cash=cash, point_value=point_value,
                    )
            if blocked:
                pending_order.state = "REJECTED"
            emit_trace('ORDER_TERMINAL', timestamp=self._bar_close_timestamp(bar, request.timeframe),
                source_key=trace_source_key(pending_order.signal), orderId=pending_order.order_id,
                lifecycleState=pending_order.state,
                appliedEntry=(position is not None and not blocked and position is not previous_position))
            session.filled_entry_budget.release(pending_order.order_id)
            if session.source_session_entry_budget is not None:
                session.source_session_entry_budget.release(pending_order.order_id)
            if observer is not None and getattr(observer, "account_recorder", None) is not None:
                observer.pending_terminal(pending_order, self._bar_close_timestamp(bar, request.timeframe))
            pending_order = None
            if position is not None and position.entry_time >= self._bar_close_timestamp(bar, request.timeframe):
                account_risk_bar = {**bar, "open": close_price, "high": close_price, "low": close_price}
    return position, cash, pending_order, pending_exit_order, account_risk_bar


async def replay_history_batch(
    self,
    run_id: str,
    workflow: Any,
    market_data: Any,
    ee_spec: ExitEngineSpec | None,
    session: _ReplaySession | None = None,
    *,
    policies: HistoricalReplayPolicies,
    total_bars: int | None = None,
    final_chunk: bool = True,
) -> _ReplaySession:
    session_policy = policies.session_policy
    frozen_entry_quantities = policies.frozen_entry_quantities
    ResearchSessionEquity = policies.session_equity_factory
    overnight_equity_allowed = policies.overnight_equity_allowed
    trading_timezone = policies.trading_timezone
    daily_entry_limit = policies.daily_entry_limit
    normalize_utc_datetime = policies.normalize_utc_datetime
    update_replay_progress = policies.update_replay_progress
    replay_bar_status = policies.replay_bar_status
    state = self._state(run_id)
    request = state.request
    next_open_schedule = getattr(request.execution, "strategyNextOpenSchedule", None)
    if next_open_schedule is not None:
        next_open_schedule.require_window(request.symbols, request.start_time, request.end_time)
    daily_clock = daily_clock_for_request(request, market_data.primary_bars)
    bars = market_data.primary_bars
    risk_spec = self._effective_risk_spec(workflow, request)
    minute_matching = MinuteMatching.from_request(request, market_data, ee_spec, risk_spec)
    opening_range = opening_range_protection_for_request(request)
    if opening_range is not None:
        validate_strategy_entry_geometry_ee(ee_spec, request.execution.strategyEntryGeometry)
        groups = risk_spec.get("rules")
        if (isinstance(groups, Mapping) and any(rule.get("enabled", True)
                for rule in (groups.get("account") or ()) if isinstance(rule, Mapping))):
            raise ValueError("opening_range_protection_account_intrabar_rules_unsupported")
    require_daily_execution_capabilities(request, risk_spec, ee_spec)
    source_entry_limit = getattr(request.execution, "strategyEntryCountLimit", None)
    risk_entry_limit = daily_entry_limit(risk_spec)
    active_entry_limits = [value for value in (risk_entry_limit,
        source_entry_limit.maxFilledEntriesPerTradingDay if source_entry_limit is not None else 0) if value > 0]
    entry_count_limit = min(active_entry_limits, default=0)
    def entry_day_timezone(symbol):
        return source_entry_limit.timezone if source_entry_limit is not None else trading_timezone(request.execution, symbol)
    observer = getattr(self, "_historical_observer", None)
    if session is None:
        state.trades.clear()
        state.markers.clear()
        state.equity_curve.clear()
        state.account_equity_path.clear()
        state.account_risk_transitions.clear()
        state.drawdown_curve.clear()
        if request.unified_runtime_shadow is not None:
            state.runtime_shadow_features.clear()
            state.runtime_shadow_signals.clear()
        state.buy_and_hold_curve.clear()
        state.daily_pnl.clear()
        state.daily_equity.clear()
        frozen_sessions = getattr(request.execution, "researchSessionWindows", None)
        from ati_shared_sdk.common.market_data.observed_bar_sessions import policy_for_request
        observed_policy = policy_for_request(request)
        state.session_equity = (
            ResearchSessionEquity(
                rows=frozen_sessions,
                start=request.start_time,
                end=request.end_time,
                timeframe=request.timeframe,
                initial_cash=request.execution.initial_cash,
                coverage_policy=getattr(request.execution, "researchBarCoveragePolicy", None),
                overnight_allowed=overnight_equity_allowed(request.execution, risk_spec),
                **({"observed_bar_policy": observed_policy} if observed_policy is not None else {}),
            )
            if frozen_sessions is not None
            else None
        )
        from .data_day_equity import ObservedDataDayEquity
        state.data_day_equity = (ObservedDataDayEquity.for_request(request)
                                 if frozen_sessions is None else None)
        state.report_bars.clear()
        state.max_drawdown = 0.0
        state.max_drawdown_pct = 0.0
        state.persisted_trade_count = 0
        cash = request.execution.initial_cash
        point_value = self._point_value(request.symbols[0])
        equity_peak = cash
        position: _OpenPosition | None = None
        pending_order: PendingEntryOrder | None = None
        pending_exit_order: PendingExitOrder | None = None
        risk_rule_groups = (
            risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
        )
        account_rules = (
            risk_rule_groups.get("account") if isinstance(risk_rule_groups, Mapping) else None
        )
        account_rule_state = (
            AccountRuleState(
                risk_spec=risk_spec if isinstance(account_rules, list) and account_rules else {"rules": {}},
                initial_balance=request.execution.initial_cash,
                timezone_name="America/Chicago",
            )
            if (isinstance(account_rules, list) and bool(account_rules))
            or (observer is not None and getattr(observer, "account_recorder", None) is not None)
            else None
        )
        session = _ReplaySession(
            cash=cash,
            point_value=point_value,
            equity_peak=equity_peak,
            account_rule_state=account_rule_state,
        )
        session.stateful_workflow = getattr(state, "stateful_history_prefix", None)
    else:
        cash, point_value, equity_peak = session.cash, session.point_value, session.equity_peak
        position, pending_order = session.position, session.pending_order
        pending_exit_order = session.pending_exit_order
        if getattr(state, 'source_account_exhausted', False):
            return session
    if opening_range is not None:
        from ati_shared_sdk.common.source_execution_contract import PineAtrState

        identity = opening_range.model_dump_json()
        if session.opening_range_atr is None:
            if session.processed_bars:
                raise ValueError("opening_range_protection_missing_atr_checkpoint")
            session.opening_range_atr = PineAtrState(length=opening_range.atrPeriod, identity=identity)
            if bars:
                for row in getattr(bars, "history_context", None) or ():
                    if row["timestamp"] >= bars[0]["timestamp"]:
                        break
                    update_opening_range_atr(session.opening_range_atr, row)
        elif session.opening_range_atr.identity != identity:
            raise ValueError("opening_range_protection_changed_atr_checkpoint")
    from .source_execution import bind_source_execution
    source_execution = bind_source_execution(session, workflow, request, bars, risk_spec, ee_spec,
        receipt=getattr(market_data, 'source_execution_history_receipt', None))
    if source_execution is not None:
        if pending_order is not None or pending_exit_order is not None:
            raise ValueError('source_execution_unexpected_pending')
        # A dedicated source marker is consumed by this owner, not legacy EE.
        ee_spec = None
        if source_execution.accounting is not None:
            state.source_execution_accounting = dict(source_execution.accounting)
    cash_session_hold = getattr(request.execution, "cashSessionHold", None)
    cash_session_rule = bool(ee_spec is not None and ee_spec.strategy_ee_spec is not None and any(
        rule.enabled and rule.type == "sourceCashSessionHold" for rule in ee_spec.strategy_ee_spec.layers.state))
    if bool(cash_session_hold) != cash_session_rule:
        raise ValueError("cash_session_hold_requires_matching_execution_and_exit_spec")
    if cash_session_hold:
        if request.timeframe != "1m" or len(request.symbols) != 1:
            raise ValueError("cash_session_hold_requires_single_symbol_minute_replay")
        ee_spec = None
    source_session_policy = getattr(request.execution, "strategySessionEntryLimit", None)
    if source_session_policy is not None:
        if request.execution.fill_model.type != "next_bar_open" or request.execution.entryCapacitySpec is not None:
            raise ValueError("source session limit v1 requires single-position next_bar_open")
        from ati_shared_sdk.common.source_session_entry_budget import SourceSessionEntryBudget
        source_session_policy.require_window(request.symbols, request.start_time, request.end_time)
        ledger = session.source_session_entry_budget
        if ledger is None:
            if session.processed_bars:
                raise ValueError("source_session_entry_checkpoint_missing")
            session.source_session_entry_budget = SourceSessionEntryBudget(source_session_policy)
        else:
            snapshot = ledger if isinstance(ledger, dict) else ledger.snapshot()
            session.source_session_entry_budget = SourceSessionEntryBudget.restore(snapshot, source_session_policy)
    elif session.source_session_entry_budget is not None:
        raise ValueError("source_session_entry_policy_removed")
    if daily_clock is not None and session.processed_bars and session.daily_clock_previous is None:
        raise ValueError("daily_clock_continuation_evidence_missing")
    if source_execution is None:
        bind_execution_feedback(
            session, workflow, request, run_id,
            runtime_mode=getattr(self, "_historical_execution_mode", "backtest"),
        )
    from .portfolio import bind_entry_capacity
    capacity = bind_entry_capacity(session, workflow, request, run_id)
    ee_atr_values = self._estimate_atr_series(bars, ee_spec) if ee_spec is not None else None
    # Order Spec is a live-trading execution policy. Historical backtests
    # must be controlled only by request.execution (for example
    # next_bar_open) so adding or editing a live Order Spec cannot change
    # the strategy's baseline backtest.
    order_spec: dict[str, Any] = {}
    entry_order_spec = self._effective_entry_order_spec(order_spec, request)
    market_close_rule = self._market_close_protection_rule(risk_spec)
    notify_interval = self._replay_notify_interval(len(bars), total_bars)
    curve_interval = self._report_series_interval(total_bars or len(bars))
    from .causal_entry_observation import begin_native_causal_batch
    begin_native_causal_batch(session, len(bars))
    workflow_config = getattr(workflow, "workflow_config", None)
    stateful_bar_evaluation = source_execution is None and getattr(workflow_config, "evaluation_mode", None) == "stateful_bar"
    if stateful_bar_evaluation:
        preparation_progress = getattr(self, "_stateful_preparation_progress", None)
        phase = preparation_progress(run_id) if callable(preparation_progress) else contextlib.nullcontext()
        async with phase:
            session.stateful_workflow = await self._prepare_stateful_workflow_replay(
                workflow,
                bars,
                request,
                market_data,
                previous=session.stateful_workflow,
                computation_replay_states=getattr(state, "stateful_computation_replay_states", None),
            )
        if session.execution_feedback is not None and session.stateful_workflow is None:
            raise ValueError("execution_feedback_adapter_context_missing")
        if session.stateful_workflow is not None:
            await self._append_log(
                run_id,
                "info",
                "Precomputed causal feature prefix for stateful replay.",
                {
                    "staticNodes": len(session.stateful_workflow.precomputed_outputs),
                    "frontierNodes": sorted(session.stateful_workflow.frontier_rows),
                    "stateMachineWarmup": getattr(session.stateful_workflow, "state_machine_warmup", {}),
                    "prefixMode": (
                        "native_checkpoint" if getattr(state, "stateful_computation_replay_states", None) is not None
                        else "full_history"
                    ),
                },
            )
    signal_key = self._signal_cache_key(workflow, request, bars=bars)
    causal_signal_computed = False
    shadow_capture_enabled = request.unified_runtime_shadow is not None
    if shadow_capture_enabled:
        from .feature_trace_pages import HistoricalFeatureTraceRows
        if not isinstance(state.runtime_shadow_features, HistoricalFeatureTraceRows):
            trace_rows = HistoricalFeatureTraceRows()
            try:
                trace_rows.extend_atomic(state.runtime_shadow_features)
            except BaseException:
                trace_rows.close()
                raise
            state.runtime_shadow_features = trace_rows
    signals: list[Mapping[str, Any] | None] | None = None
    if source_execution is not None:
        signals = [None] * len(bars)
    elif stateful_bar_evaluation:
        await self._append_log(
            run_id,
            "info",
            "Using stateful per-bar workflow evaluation with authoritative position context.",
            {"evaluationMode": "stateful_bar", "signalCache": "disabled"},
        )
    elif getattr(state, "computation_replay_states", None) is not None:
        # Cache hits cannot advance native recursive state. One immutable
        # run owns its checkpoints and consumes every source row once.
        signals = await asyncio.to_thread(
            self._try_compute_full_workflow_signal_rows,
            workflow,
            bars,
            request,
            market_data,
            computation_replay_states=state.computation_replay_states,
            feature_checkpoint_replay=getattr(state, "feature_checkpoint_replay", None),
            feature_trace_sink=state.runtime_shadow_features if shadow_capture_enabled else None,
        )
        if signals is None:
            raise ValueError("Backtest checkpoint replay did not produce signal rows.")
        signals = self._apply_trend_guardrails_to_signals(
            signals,
            workflow=workflow,
            market_data=market_data,
            session_windows=getattr(request.execution, "researchSessionWindows", None),
        )
        signals = self._apply_volatility_range_gate_to_signals(
            signals, bars=bars, workflow=workflow
        )
    elif not stateful_bar_evaluation:
        signal_lock = self._signal_locks.setdefault(signal_key, asyncio.Lock())
        async with signal_lock:
            if signals is None and not shadow_capture_enabled and self._repository is not None:
                persisted_signals = await self._repository.get_cached_signals(
                    signal_key,
                    max_age_seconds=self._configured_signal_cache_ttl_seconds(),
                )
                if persisted_signals is not None and len(persisted_signals) == len(bars):
                    signals = persisted_signals
                    await self._append_log(
                        run_id,
                        "info",
                        "Using cached workflow signals.",
                        {"source": "database", **self._signal_log_context(signals)},
                    )
            signal_claimed = False
            claim_cache = (
                getattr(self._repository, "claim_signal_cache", None)
                if self._repository is not None and not shadow_capture_enabled
                else None
            )
            release_claim = (
                getattr(self._repository, "release_signal_cache_claim", None)
                if self._repository is not None and not shadow_capture_enabled
                else None
            )
            renew_claim = (
                getattr(self._repository, "renew_signal_cache_claim", None)
                if self._repository is not None and not shadow_capture_enabled
                else None
            )
            if signals is None and callable(claim_cache):
                signal_claimed = await claim_cache(signal_key, run_id)
                if not signal_claimed:
                    await self._append_log(
                        run_id,
                        "info",
                        "Waiting for shared workflow signals computed by another batch variant.",
                        {"source": "database", "cacheKey": signal_key},
                    )
                    while signals is None:
                        await asyncio.sleep(0.5)
                        persisted_signals = await self._repository.get_cached_signals(
                            signal_key,
                            max_age_seconds=self._configured_signal_cache_ttl_seconds(),
                        )
                        if persisted_signals is not None and len(persisted_signals) == len(bars):
                            signals = persisted_signals
                            await self._append_log(
                                run_id,
                                "info",
                                "Using cached workflow signals.",
                                {"source": "database-shared", **self._signal_log_context(signals)},
                            )
                            break
                        signal_claimed = await claim_cache(signal_key, run_id)
                        if signal_claimed:
                            break
            if signals is None:
                claim_renewal_done = asyncio.Event()
                claim_renewal_task: asyncio.Task[None] | None = None

                async def _renew_claim_while_computing() -> None:
                    while True:
                        try:
                            await asyncio.wait_for(
                                claim_renewal_done.wait(),
                                timeout=30.0,
                            )
                            return
                        except TimeoutError:
                            if not await renew_claim(signal_key, run_id):
                                raise RuntimeError(
                                    "Lost the shared signal computation claim while the producer was active."
                                )

                try:
                    if signal_claimed and callable(renew_claim):
                        claim_renewal_task = asyncio.create_task(
                            _renew_claim_while_computing(),
                            name=f"studio-signal-claim-renewal:{run_id}",
                        )
                    signal_done = asyncio.Event()
                    signal_heartbeat = asyncio.create_task(
                        self._heartbeat_status(
                            run_id,
                            signal_done,
                            "Computing workflow signals",
                            start_progress=0.08,
                            end_progress=0.15,
                            include_bars=False,
                        )
                    )
                    try:
                        signals = await asyncio.to_thread(
                            self._try_compute_fast_signals,
                            workflow,
                            bars,
                            request,
                            market_data,
                            feature_trace_sink=(
                                state.runtime_shadow_features if shadow_capture_enabled else None
                            ),
                        )
                    finally:
                        signal_done.set()
                        with contextlib.suppress(asyncio.CancelledError):
                            await signal_heartbeat
                    if signals is not None:
                        causal_signal_computed = True
                        if self._repository is not None:
                            await self._repository.save_cached_signals(signal_key, signals)
                finally:
                    claim_renewal_done.set()
                    try:
                        if claim_renewal_task is not None:
                            await claim_renewal_task
                    finally:
                        if signal_claimed and callable(release_claim):
                            await release_claim(signal_key, run_id)
    if signals is not None and getattr(state, "computation_replay_states", None) is None:
        from .causal_entry_observation import observe_native_signal_cache
        await observe_native_signal_cache(signal_key, signals, computed=causal_signal_computed)
    if signals is not None:
        await self._append_log(
            run_id,
            "info",
            "Using optimized workflow signals for matching symbol/timeframe/date range.",
            self._signal_log_context(signals),
        )
    if capacity is not None:
        from .portfolio import replay_portfolio_batch
        result = await replay_portfolio_batch(self, run_id=run_id, workflow=workflow,
            market_data=market_data, ee_spec=ee_spec, session=session, policies=policies,
            total_bars=total_bars, final_chunk=final_chunk, signals=signals,
            stateful_bar_evaluation=stateful_bar_evaluation, risk_spec=risk_spec,
            ee_atr_values=ee_atr_values, entry_order_spec=entry_order_spec,
            market_close_rule=market_close_rule, observer=observer,
            entry_day_timezone=entry_day_timezone, source_entry_limit=source_entry_limit,
            entry_count_limit=entry_count_limit, curve_interval=curve_interval, notify_interval=notify_interval)
        await persist_feature_observation(self, run_id, result, final_chunk=final_chunk)
        return result
    last_cooperative_yield = time.monotonic()
    processed_in_batch = 0
    exhausted = False
    stop_on_exhaustion = (source_execution is not None and source_execution.scoring is not None
                          and getattr(request.execution, 'sourceSelectionBinding', None) is None)
    for index, bar in enumerate(bars):
        # A thousand synchronous incremental bars can starve meter renewal even
        # when every individual bar is fast. Yield without changing bar order,
        # economic state, signal outputs or progress-write cadence. Cancellation
        # is delivered before the next bar applies any simulated fills.
        last_cooperative_yield = await _cooperate_replay(last_cooperative_yield)
        source_bar = bar
        if daily_clock is not None:
            bar, session.daily_clock_previous = daily_clock.view(source_bar, session.daily_clock_previous)
        if source_execution is not None and source_execution.scoring is not None:
            source_execution.scoring.before_bar(
                opened=bar['timestamp'], closed=self._bar_close_timestamp(bar, request.timeframe),
                cash=cash, mark=float(bar['open']), position=position, point_value=point_value)
        exposed_before = position is not None
        trade_count_before = len(state.trades)
        emitted_signal_count_before=state.emitted_signal_count
        current_time = bar["timestamp"]
        if session.execution_feedback is not None:
            # Freeze before pending fills: a fill on B is first visible on B+1.
            session.stateful_workflow.execution_feedback_snapshot = session.execution_feedback.begin_bar(
                session.processed_bars + index, current_time
            )
        raw_signal = signals[index] if signals is not None else None
        decision_close = minute_matching.decision_close(bar) if minute_matching is not None else None
        opening_range_atr = None
        if opening_range is not None:
            decision_close = self._bar_close_timestamp(bar, request.timeframe)
            opening_range_atr = update_opening_range_atr(session.opening_range_atr, bar)
        open_bar = opening_view(bar)
        if minute_matching is not None and (pending_order is not None or position is not None):
            if (pending_order is not None
                    and _exact_next_open_epoch(pending_order.signal, pending_order.created_at) != current_time.timestamp()
                    or position is not None and session.minute_matching_previous_close != current_time):
                raise ValueError("minute_matching_next_decision_interval_missing")
            first_minute = minute_matching.bar(current_time)
            price = first_minute["open"]
            open_bar = {**first_minute, "high": price, "low": price, "close": price, "volume": 0.0}
        if minute_matching is not None:
            session.minute_matching_previous_close = decision_close
        # Session safety runs before pending fills, so a missing cutoff bar
        # cannot be hidden by a next-session pending exit fill.
        position, cash, pending_order, pending_exit_order = _advance_lot_open(
            self, state=state, request=request, session=session, position=position,
            pending_order=pending_order, pending_exit_order=pending_exit_order,
            bar=open_bar, index=index, current_time=current_time, cash=cash,
            point_value=point_value, ee_spec=ee_spec, ee_atr_values=ee_atr_values,
            session_policy=session_policy, market_close_rule=market_close_rule,
            observer=observer, entry_day_timezone=entry_day_timezone, risk_spec=risk_spec,
            opening_range=opening_range is not None,
        )
        if minute_matching is not None and position is not None:
            for minute_bar in minute_matching.span(current_time, decision_close):
                if (position.entry_time == minute_bar["timestamp"] and session.account_rule_state is not None
                        and observer is not None and getattr(observer, "account_recorder", None) is not None):
                    _, equity = historical_position_equity_observation(
                        cash=cash, entry_price=position.entry_price, side=position.side,
                        quantity=position.quantity, point_value=point_value, bar=minute_bar,
                        protective_stop=position.stop_loss, symbol=position.symbol,
                    )
                    observed_fill = session.account_rule_state.advance(
                        timestamp=minute_bar["timestamp"], equity=equity, balance=cash,
                    )
                    observer.account_recorder.observation(session.account_rule_state, observed_fill,
                        bar=minute_bar, position=position, timeframe="1m")
                position, cash, pending_order, pending_exit_order = _advance_lot_protection(
                    self, state=state, position=position, pending_order=pending_order, pending_exit_order=pending_exit_order,
                    bar=minute_bar, timeframe="1m", cash=cash, point_value=point_value,
                    session_policy=session_policy, market_close_rule=market_close_rule, observer=observer,
                    current_time=minute_bar["timestamp"], minute_matching=True,
                )
                if position is None:
                    break
        if source_execution is not None:
            fill = source_execution.old_protection_fill(position, bar)
            if fill is not None:
                price, reason, at = fill
                position, cash = self._close_position(state=state, position=position, bar=bar,
                    price=price, cash=cash, point_value=point_value, reason=reason, ee_rule_id="source-pine-atr-bracket",
                    exit_time=at or self._bar_close_timestamp(bar, request.timeframe))
                source_execution.bracket = None
            if position is not None:
                self._update_excursion(position, float(bar['close']))
        if daily_clock is not None:
            current_time = bar["end"]
        if stateful_bar_evaluation:
            raw_signal = await self._run_stateful_workflow_bar(
                workflow,
                bars,
                index,
                request,
                market_data,
                position,
                replay_context=session.stateful_workflow,
                **({'pending_order': pending_order, 'pending_exit_order': pending_exit_order}
                   if any(n.enabled and (n.type == 'decision.signal_rule_engine'
                          and n.config.get('entryExecutionGate') == 'flat_no_pending.v1'
                          or n.type == 'feature.state_machine' and n.config.get('executionPositionContext') == 'native_flat_pending.v1') for n in workflow.nodes) else {}),
            )
            if raw_signal is not None:
                state.stateful_signal_count += 1
                if state.stateful_signal_count <= 20 or state.stateful_signal_count % 250 == 0:
                    state.stateful_signal_log_count += 1
                    await self._append_log(
                        run_id,
                        "info",
                        "Stateful workflow emitted a signal.",
                        {
                            "signalCount": state.stateful_signal_count,
                            "timestamp": self._signal_timestamp_value(raw_signal),
                            "action": raw_signal.get("action"),
                            "side": raw_signal.get("side"),
                            "quantity": raw_signal.get("quantity")
                            or raw_signal.get("targetQuantity"),
                            "producerNodeId": raw_signal.get("producerNodeId"),
                            "routeKey": raw_signal.get("routeKey"),
                        },
                    )
        elif signals is None:
            raise ValueError(
                "Workflow did not produce vectorized signal rows for the requested backtest."
            )
        if source_execution is None and getattr(self, "_step_signal_provider", None) is not None:
            raw_signal = self._step_signal_provider(dict(source_bar),
                self._step_snapshot(bar, position, cash, point_value, session, pending_order))
        source_projected = None
        source_close_exit = None
        if source_execution is not None:
            already_exhausted = False
            if stop_on_exhaustion and source_execution.scoring.baseline is not None:
                close_equity = cash if position is None else historical_position_equity_observation(
                    cash=cash, entry_price=position.entry_price, side=position.side,
                    quantity=position.quantity, point_value=point_value, bar=bar,
                )[0]
                already_exhausted = close_equity <= 0
            if already_exhausted:
                raw_signal = None
            else:
                raw_signal, source_projected, source_close_exit = source_execution.evaluate_close(
                    position, bar, self._bar_close_timestamp(bar, request.timeframe))
        source_signal_identity = ({k:raw_signal.get(k) for k in ('action','side','intent','quantity','symbol','orderType')}
                                  if source_execution is not None and raw_signal is not None else None)
        raw_signal = bind_daily_signal(raw_signal, bar)
        if decision_close is not None:
            raw_signal = bind_closed_entry_signal(self, raw_signal, decision_close,
                contract="minute_matching" if minute_matching is not None else "opening_range_protection")
        record_historical_signal_batch(state, raw_signal, self._signal_timestamp_value)
        raw_signal = frozen_entry_quantities(request.execution, raw_signal)
        if request.unified_runtime_shadow is not None:
            self._record_runtime_shadow_signals(state, raw_signal)
        if observer is not None:
            # The source-owned reversal releases its lot before the new order's admission.
            admission_position = None if source_execution is not None and raw_signal is not None else position
            raw_signal = observer.source_batch(raw_signal, bar, session.processed_bars + index,
                                               position=admission_position, pending=pending_order)
        raw_signal = trace_signal_batch(raw_signal, bar, session.processed_bars + index)
        if source_execution is not None:
            actual = ({k:raw_signal.get(k) for k in ('action','side','intent','quantity','symbol','orderType')}
                      if raw_signal is not None else None)
            if actual != source_signal_identity:
                raise ValueError('source_execution_signal_owner_mutated')
        signal = self._select_backtest_signal(raw_signal, position=position)
        # Capture admission against the position observed by this source batch.
        # A protective/account exit later in this bar cannot turn a previously
        # held-position entry observation into a fresh entry intent.
        entry_candidates = (
            raw_signal.get("_backtestCandidates", [raw_signal])
            if position is None and isinstance(raw_signal, Mapping)
            else [signal]
            if signal is not None
            and str(signal.get("intent") or signal.get("action") or "").upper() == "REVERSE"
            else []
        )
        if source_execution is not None:
            entry_candidates = raw_signal.get("_backtestCandidates", [raw_signal]) if raw_signal is not None else []
            if len(entry_candidates) > 1:
                raise ValueError("source_execution_signal_owner_mutated")
            signal = entry_candidates[0] if entry_candidates else None
        # A newly filled bar-close reference target has no exposure to the
        # preceding bar range. Account risk sees only the observable close.
        account_risk_bar = bar
        if (position is not None and position.entry_order.get("referenceTakeProfitProtection")
                and position.entry_time >= self._bar_close_timestamp(bar, request.timeframe)):
            account_risk_bar = {**bar, "open": bar["close"], "high": bar["close"], "low": bar["close"]}
        intrabar_account_risk_trigger: dict[str, Any] | None = None
        if session.account_rule_state is not None:
            # Advance the trading session before admitting a signal even
            # when flat. Otherwise yesterday's session lock suppresses the
            # first entry of a new session until the end-of-bar update.
            adverse_equity = cash
            if position is not None:
                _, adverse_equity = historical_position_equity_observation(
                    cash=cash,
                    entry_price=position.entry_price,
                    side=position.side,
                    quantity=position.quantity,
                    point_value=point_value,
                    bar=account_risk_bar,
                    protective_stop=position.stop_loss,
                    symbol=position.symbol,
                )
            intrabar_transition = session.account_rule_state.advance(
                timestamp=current_time,
                equity=adverse_equity,
                balance=cash,
            )
            if observer is not None and getattr(observer, "account_recorder", None) is not None:
                observer.account_recorder.observation(session.account_rule_state, intrabar_transition,
                    bar=bar, position=position, timeframe=request.timeframe)
            if intrabar_transition.new_hard_breach or intrabar_transition.new_session_lock:
                state.account_equity_path.append(
                    {"timestamp": current_time.isoformat(), "equity": adverse_equity}
                )
                intrabar_account_risk_trigger = {
                    "type": "account_risk",
                    "ruleId": self._account_risk_rule_id(
                        risk_spec,
                        "equity_floor" if intrabar_transition.hard_breach else "period_loss_limit",
                        window=None if intrabar_transition.hard_breach else "trading_session",
                    ),
                    "timestamp": intrabar_transition.timestamp,
                    "sessionDate": intrabar_transition.session_date,
                    "equity": intrabar_transition.equity,
                    "balance": intrabar_transition.balance,
                    "equityFloor": intrabar_transition.equity_floor,
                    "hardBreach": intrabar_transition.hard_breach,
                    "sessionLocked": intrabar_transition.session_locked,
                    "action": intrabar_transition.action,
                    "reason": (
                        f"intrabar equity {intrabar_transition.equity:.2f} <= trailing floor "
                        f"{intrabar_transition.equity_floor:.2f}"
                        if intrabar_transition.hard_breach
                        else f"trading-session loss limit triggered by intrabar equity {intrabar_transition.equity:.2f}"
                    ),
                }
                state.account_risk_transitions.append(intrabar_account_risk_trigger)
            if intrabar_transition.action != "allow" and position is not None:
                trigger_equity = (
                    intrabar_transition.equity_floor
                    if intrabar_transition.hard_breach
                    else session.account_rule_state.session_start_balance
                    - abs(session.account_rule_state.daily_loss_amount or 0.0)
                )
                liquidation_fill = historical_account_limit_fill(
                    cash=cash,
                    entry_price=position.entry_price,
                    side=position.side,
                    quantity=position.quantity,
                    point_value=point_value,
                    trigger_equity=trigger_equity,
                    bar=account_risk_bar,
                    symbol=position.symbol,
                )
                position, cash = self._close_position(
                    state=state,
                    position=position,
                    bar=bar,
                    price=liquidation_fill.price,
                    protection_fill=liquidation_fill,
                    cash=cash,
                    point_value=point_value,
                    reason=intrabar_transition.action,
                    ee_rule_id=(
                        "account.maximum_loss_limit"
                        if intrabar_transition.hard_breach
                        else "optional.daily_loss_limit"
                    ),
                    exit_time=self._bar_close_timestamp(bar, request.timeframe),
                )
                if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                    observer.pending_terminal(pending_order, current_time)
                pending_order = None
                pending_exit_order = None
                if state.trades and intrabar_account_risk_trigger is not None:
                    state.trades[-1].risk_trigger = dict(intrabar_account_risk_trigger)
        if source_execution is None:
            position, cash, pending_order, pending_exit_order, signal = _advance_lot_exits(
                self, state=state, request=request, session=session, position=position,
                pending_order=pending_order, pending_exit_order=pending_exit_order,
                bar=bar, index=index, cash=cash, point_value=point_value,
                signal=signal, raw_signal=raw_signal, ee_spec=ee_spec,
                ee_atr_values=ee_atr_values, session_policy=session_policy,
                market_close_rule=market_close_rule, risk_spec=risk_spec,
                order_spec=order_spec, observer=observer, current_time=current_time,
                minute_matching=minute_matching is not None,
                opening_range=opening_range, opening_range_atr=opening_range_atr,
            )
            if (getattr(request.execution.fill_model, "sameOpenReentry", False)
                    and position is not None and pending_exit_order is not None
                    and pending_exit_order.created_bar_index == session.processed_bars + index
                    and isinstance(raw_signal, Mapping)):
                entry_candidates = raw_signal.get("_backtestCandidates", [raw_signal])
        elif source_close_exit is not None and position is not None:
            position, cash = self._close_position(state=state, position=position, bar=bar,
                price=float(bar['close']), cash=cash, point_value=point_value,
                reason=source_close_exit, ee_rule_id='source-pine-atr-bracket',
                exit_time=self._bar_close_timestamp(bar, request.timeframe))
        elif signal is not None and position is not None:
            # The source submits an opposite qty=1 entry: close the old lot,
            # then open one unit at the same closing tick, without recalculation.
            position, cash = self._close_position(state=state, position=position, bar=bar,
                price=float(bar['close']), cash=cash, point_value=point_value,
                reason='source_reverse', ee_rule_id='source-pine-entry-reversal', exit_time=self._bar_close_timestamp(bar, request.timeframe))
        account_rules_allow_entry = session.account_rule_state is None or (
            not session.account_rule_state.hard_breach
            and not session.account_rule_state.session_locked
        )
        entry_suppressed_at_exhaustion = False
        for signal in entry_candidates:
            if stop_on_exhaustion and source_execution.scoring.baseline is not None and cash <= 0:
                entry_suppressed_at_exhaustion = True
                break
            position, cash, pending_order, pending_exit_order, filled_risk_bar = await _advance_entry(
                self, state=state, request=request, session=session, signal=signal,
                position=position, pending_order=pending_order, pending_exit_order=pending_exit_order,
                bar=bar, index=index, current_time=decision_close or current_time, cash=cash,
                point_value=point_value, ee_spec=ee_spec, ee_atr_values=ee_atr_values,
                session_policy=session_policy, market_close_rule=market_close_rule,
                risk_spec=risk_spec, entry_order_spec=entry_order_spec, observer=observer,
                entry_day_timezone=entry_day_timezone, source_entry_limit=source_entry_limit,
                entry_count_limit=entry_count_limit, risk_entry_limit=risk_entry_limit, account_rules_allow_entry=account_rules_allow_entry,
            )
            if filled_risk_bar is not None:
                account_risk_bar = filled_risk_bar
        if source_execution is not None:
            source_execution.after_close(position, source_projected)
        equity = cash
        risk_equity = cash
        if position is not None:
            equity, risk_equity = historical_position_equity_observation(
                cash=cash,
                entry_price=position.entry_price,
                side=position.side,
                quantity=position.quantity,
                point_value=point_value,
                bar=account_risk_bar,
            )
        if source_execution is not None:
            state.source_execution_accounting = {
                **({'sourceFeeOverrideHash':source_execution.fee_override.override_hash} if source_execution.fee_override is not None else {}),
                'schemaVersion':'source-execution-accounting.v1',
                'contractHash':source_execution.contract.contract_hash,
                'bindingHash':source_execution.binding.binding_hash,
                'lastTimestamp':self._bar_close_timestamp(bar, request.timeframe).isoformat(),
                'cash':cash, 'equity':equity,
                'openEntryCommission':position.entry_order['sourceEntryCommissionPaid'] if position else 0.0,
                'positionQuantity':position.quantity if position else 0.0,
                'positionSide':position.side if position else None,
                'entryPrice':position.entry_price if position else None,
                'pointValue':point_value, 'lastMark':float(bar['close']),
            }
            source_execution.accounting = dict(state.source_execution_accounting)
            if source_execution.scoring is not None:
                source_execution.scoring.after_bar(
                    closed=self._bar_close_timestamp(bar, request.timeframe), cash=cash, equity=equity,mark=float(bar['close']),
                    trades=state.trades[trade_count_before:],
                    emitted_signals=state.emitted_signal_count-emitted_signal_count_before,
                    entry_signals=int(source_signal_identity is not None),
                    entry_suppressed_at_exhaustion=entry_suppressed_at_exhaustion,
                    filled_orders=len(state.trades)-trade_count_before+int(position is not None and
                        position.entry_time==self._bar_close_timestamp(bar,request.timeframe)),
                    new_entry_commission=(position.entry_order['sourceEntryCommissionPaid']
                        if position is not None and position.entry_time==self._bar_close_timestamp(bar,request.timeframe) else 0.0))
                exhausted = stop_on_exhaustion and source_execution.scoring.baseline is not None and equity <= 0
        state.account_equity_path.append(
            {"timestamp": current_time.isoformat(), "equity": risk_equity}
        )
        if session.account_rule_state is not None:
            transition = session.account_rule_state.advance(
                timestamp=current_time, equity=risk_equity, balance=cash
            )
            if observer is not None and getattr(observer, "account_recorder", None) is not None:
                observer.account_recorder.observation(session.account_rule_state, transition,
                    bar=bar, position=position, timeframe=request.timeframe)
            risk_trigger: dict[str, Any] | None = intrabar_account_risk_trigger
            if transition.new_hard_breach or transition.new_session_lock:
                risk_trigger = {
                    "type": "account_risk",
                    "ruleId": self._account_risk_rule_id(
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
                    "reason": (
                        f"equity {transition.equity:.2f} <= trailing floor "
                        f"{transition.equity_floor:.2f}"
                        if transition.hard_breach
                        else f"trading-session loss limit triggered at equity {transition.equity:.2f}"
                    ),
                }
                state.account_risk_transitions.append(risk_trigger)
                bar_close_time = self._bar_close_timestamp(bar, request.timeframe)
                if state.trades and state.trades[-1].exit_time in {current_time, bar_close_time}:
                    state.trades[-1].risk_trigger = dict(risk_trigger)
            if transition.action != "allow":
                if observer is not None and getattr(observer, "account_recorder", None) is not None and pending_order is not None:
                    observer.pending_terminal(pending_order, current_time)
                pending_order = None
                pending_exit_order = None
                if position is not None:
                    trigger_equity = (
                        transition.equity_floor
                        if transition.hard_breach
                        else session.account_rule_state.session_start_balance
                        - abs(session.account_rule_state.daily_loss_amount or 0.0)
                    )
                    liquidation_fill = historical_account_limit_fill(
                        cash=cash,
                        entry_price=position.entry_price,
                        side=position.side,
                        quantity=position.quantity,
                        point_value=point_value,
                        trigger_equity=trigger_equity,
                        bar=account_risk_bar,
                        symbol=position.symbol,
                    )
                    position, cash = self._close_position(
                        state=state,
                        position=position,
                        bar=bar,
                        price=liquidation_fill.price,
                        protection_fill=liquidation_fill,
                        cash=cash,
                        point_value=point_value,
                        reason=transition.action,
                        ee_rule_id="account.maximum_loss_limit"
                        if transition.hard_breach
                        else "optional.daily_loss_limit",
                    )
                    latest_risk_trigger = risk_trigger or (
                        state.account_risk_transitions[-1]
                        if state.account_risk_transitions
                        else None
                    )
                    if state.trades and latest_risk_trigger is not None:
                        state.trades[-1].risk_trigger = dict(latest_risk_trigger)
                    equity = cash
                    state.account_equity_path.append(
                        {"timestamp": current_time.isoformat(), "equity": equity}
                    )
        if observer is not None:
            observer.account_observed()
        equity_peak = max(equity_peak, equity)
        drawdown = equity_peak - equity
        state.max_drawdown = max(state.max_drawdown, drawdown)
        if equity_peak > 0:
            state.max_drawdown_pct = max(state.max_drawdown_pct, drawdown / equity_peak)
        if getattr(state, "session_equity", None) is not None:
            state.session_equity.observe_bar(
                bar,
                equity=equity,
                cash=cash,
                exposed_before=exposed_before,
                exposed_after=position is not None,
                trades=state.trades[trade_count_before:],
                **({"source_open_entry_commission": position.entry_order["sourceEntryCommissionPaid"] if position else 0.0}
                   if source_execution is not None else {}),
            )
        if getattr(state, "data_day_equity", None) is not None:
            state.data_day_equity.observe_bar(bar, equity=equity,
                                             trades=state.trades[trade_count_before:])
        # Report days use the declared market zone, independently of the
        # UTC instant and the account policy's Chicago trading session.
        state.daily_equity[
            normalize_utc_datetime(current_time)
            .astimezone(_BACKTEST_MARKET_ZONE)
            .date()
            .isoformat()
        ] = equity
        # Reporting samples follow the complete replay's clock. Restarting the
        # modulus or forcing endpoints at every private batch changes the saved
        # curve despite identical economics. Only the true final batch owns
        # the final endpoint; boundary liquidation still records its own point.
        replay_index = session.processed_bars + index
        if exhausted or replay_index == 0 or (final_chunk and index == len(bars) - 1) or replay_index % curve_interval == 0:
            state.equity_curve.append({"time": current_time.isoformat(), "value": equity})
            state.drawdown_curve.append({"time": current_time.isoformat(), "value": drawdown})
        # A frozen economic window ends at its actual last exchange close,
        # not at a later context bar or the end of an arbitrary replay chunk.
        # Keep all source bars and the strict equity guard. Settle the already
        # requested boundary liquidation at its observable price before later
        # context is replayed, using the same ledger/report path as below.
        session_equity = getattr(state, "session_equity", None)
        if (position is not None and request.execution.flatten_at_end
                and session_equity is not None
                and session_equity.is_final_session_close(bar)):
            assert_terminal_exit_open_available(pending_exit_order)
            session_policy.assert_complete(
                request.execution, position.entry_time, request.timeframe,
                request.end_time, symbol=position.symbol,
            )
            position, cash = self._close_position(
                state=state, position=position, bar=bar,
                price=float(bar["close"]), cash=cash, point_value=point_value,
                reason="flatten_at_end", ee_rule_id=None,
                exit_time=self._bar_close_timestamp(bar, request.timeframe),
            )
            equity_peak = self._record_terminal_equity(state, bar, cash, equity_peak)
            await self._persist_pending_trades(run_id)
        if getattr(self, "_step_observer", None) is not None:
            self._step_observer(dict(bar), self._step_snapshot(
                bar, position, cash, point_value, session, pending_order))
        processed_in_batch = index + 1
        state.summary.processed_bars = session.processed_bars + processed_in_batch
        state.summary.current_bar_time = current_time
        update_replay_progress(state, batch_processed=index + 1, batch_total=len(bars),
            processed_bars=session.processed_bars + index + 1,
            total_bars=total_bars or len(bars))
        state.summary.live_trade_count = len(state.trades)
        if index % notify_interval == 0 or index == len(bars) - 1:
            state.summary.status_message = (
                f"{self._virtual_chunk_status_prefix(state)}"
                + replay_bar_status(state, batch_processed=index + 1, batch_total=len(bars),
                    processed_bars=session.processed_bars + index + 1,
                    total_bars=total_bars or len(bars))
            )
            state.summary.updated_at = datetime.now(UTC)
            await self._persist_run_now(run_id)
            await self._notify(run_id)
        if session.execution_feedback is not None:
            # Failed graph/economic/progress evaluation leaves the snapshot
            # unacknowledged. Native process retries replay the frozen origin.
            session.execution_feedback.commit_bar(session.processed_bars + index)
        if exhausted:
            state.source_account_exhausted = True
            break
    terminal_bar = bar if daily_clock is not None and bars else (bars[-1] if bars else None)
    if minute_matching is not None and final_chunk and pending_order is not None:
        raise ValueError("minute_matching_next_open_unavailable_at_window_end")
    if position is not None and final_chunk and not exhausted:
        if cash_session_hold:
            raise ValueError("cash_session_hold_exit_open_not_observed")
        assert_terminal_exit_open_available(pending_exit_order)
        session_policy.assert_complete(
            request.execution,
            position.entry_time,
            request.timeframe,
            request.end_time,
            symbol=position.symbol,
        )
    if position is not None and request.execution.flatten_at_end and final_chunk and not exhausted:
        position, cash = self._close_position(
            state=state,
            position=position,
            bar=terminal_bar,
            price=float(terminal_bar["close"]),
            cash=cash,
            point_value=point_value,
            reason="flatten_at_end",
            ee_rule_id=None,
            exit_time=self._bar_close_timestamp(terminal_bar, request.timeframe),
        )
        equity_peak = self._record_terminal_equity(state, terminal_bar, cash, equity_peak)
        await self._persist_pending_trades(run_id)
    session.cash = cash
    session.point_value = point_value
    session.equity_peak = equity_peak
    session.position = position
    session.pending_order = pending_order
    session.pending_exit_order = pending_exit_order
    if bars:
        session.previous_bar_ee_atr = ee_atr_values[-1] if ee_atr_values else None
    session.processed_bars += processed_in_batch
    if source_execution is not None and source_execution.scoring is not None:
        state.source_scoring_checkpoint=source_execution.scoring.snapshot()
    await persist_feature_observation(self, run_id, session, final_chunk=final_chunk)
    return session








