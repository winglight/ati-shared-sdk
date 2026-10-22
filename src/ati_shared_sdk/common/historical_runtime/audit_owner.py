"""Passive fill/risk observations shared by historical replay hosts."""
class HistoricalAuditOwner:
    def _entry_risk_allows(self, risk_spec, signal, request, session, **kwargs):
        self._historical_observer.current_risk_decisions = []
        allowed = super()._entry_risk_allows(risk_spec, signal, request, session, **kwargs)
        self._historical_observer.risk(signal, allowed=allowed)
        return allowed


    def _apply_signal(self, **kwargs):
        position, cash = super()._apply_signal(**kwargs)
        if position is not None:
            signal = kwargs["signal"]
            key = signal.get("sourceSignalKey")
            self._historical_observer.fill(
                key,
                quantity=position.quantity,
                price=position.entry_price,
                timestamp=position.entry_time,
            )
            order = self.orders_by_source[key]
            order["historicalExecution"] = {
                "state": "FILLED",
                "quantity": position.quantity,
                "timestamp": position.entry_time.isoformat(),
                "price": position.entry_price,
            }
            position.entry_order.update(
                sourceSignalKey=key,
                timestamp=order["timestamp"],
                filledEntryQuantity=position.quantity,
            )
            recorder = self._historical_observer.account_recorder
            if recorder is not None:
                seq = self._historical_observer.pending_sequences.pop(key, None)
                if seq is not None:
                    recorder.pending(key, state="FILLED", pending_kind="entry",
                        event_time=position.entry_time.isoformat(), quantity=position.quantity,
                        submission_sequence=seq)
                recorder.fill(order, position)
        return position, cash


    def _close_position(self, **kwargs):
        from copy import copy
        original = copy(kwargs["position"])
        result = super()._close_position(**kwargs)
        # Preserve the actual replay counter; elapsed wall time would include
        # session gaps and cannot substitute for completed holding bars.
        context=getattr(kwargs['position'],'ee_context',None)
        if context is not None:
            self.state.trades[-1].__pydantic_extra__['holdingBars']=context.state_metrics.holding_bars
        self.state.trades[-1].__pydantic_extra__["entryOrder"] = dict(
            kwargs["position"].entry_order
        )
        recorder = self._historical_observer.account_recorder
        if recorder is not None:
            trade = self.state.trades[-1].model_dump(mode="json", by_alias=True)
            original.quantity = trade["quantity"]
            recorder.settlement(trade, original, balance=result[1])
        return result

