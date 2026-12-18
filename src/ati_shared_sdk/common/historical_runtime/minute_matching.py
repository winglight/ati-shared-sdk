"""Standing brackets matched on real minutes inside a closed decision clock."""

from collections.abc import Mapping
from datetime import timedelta
import math

from ..order_lifecycle import _next_open_clock, historical_bar_close_time
from ..risk_ee_spec import resolve_ee_rule_semantic
from ..session_risk import session_utc
from ..strategy_execution import validate_strategy_entry_geometry_ee


_MINUTE = timedelta(minutes=1)


class MinuteMatching:
    @classmethod
    def from_request(cls, request, market_data, ee_spec, risk_spec):
        execution = request.execution
        geometry = getattr(execution, "strategyEntryGeometry", None)
        if geometry is None or geometry.matchingTimeframe is None:
            return None
        close_policy = execution.strategySessionClose
        if (request.timeframe != "5m" or len(request.symbols) != 1
                or execution.fill_model.type != "next_bar_open" or execution.fill_model.sameOpenReentry
                or execution.flatten_at_end or execution.allow_pyramiding or execution.max_holding_bars
                or execution.entryCapacitySpec is not None or execution.sharedAccountReplay
                or execution.sourceExecutionContract is not None or execution.dailyExecutionClock is not None
                or execution.strategyNextOpenSchedule is not None
                or close_policy is None or close_policy.liquidationPricePolicy != "deadline_bar_close"):
            raise ValueError("minute_matching_requires_single_5m_next_open_with_exact_session_close")
        _, target = validate_strategy_entry_geometry_ee(ee_spec)
        if resolve_ee_rule_semantic(target.type, target.params) != "take_profit.rr":
            raise ValueError("minute_matching_requires_reference_stop_and_fill_based_rr")
        groups = risk_spec.get("rules")
        if (isinstance(groups, Mapping) and any(rule.get("enabled", True)
                for rule in (groups.get("account") or ()) if isinstance(rule, Mapping))):
            raise ValueError("minute_matching_account_intrabar_rules_unsupported")
        symbol = request.symbols[0].strip().upper()
        source = getattr(market_data, "bars_by_key", {}).get((symbol, "1m"))
        if not source:
            raise ValueError("minute_matching_bound_1m_source_required")
        return cls(source, symbol)

    def __init__(self, source, symbol):
        self.rows = {}
        for row in source:
            at = session_utc(row.get("timestamp") or row.get("time"))
            if at in self.rows:
                raise ValueError(f"minute_matching_duplicate_1m_bar: {at.isoformat()}")
            if (at.second or at.microsecond or row.get("symbol", symbol) != symbol
                    or row.get("timeframe", "1m") != "1m"):
                raise ValueError(f"minute_matching_invalid_1m_identity: {at.isoformat()}")
            self.rows[at] = row

    def bar(self, at):
        row = self.rows.get(at)
        if row is None:
            raise ValueError(f"minute_matching_missing_1m_bar: {at.isoformat()}")
        prices = [row.get(key) for key in ("open", "high", "low", "close")]
        if (any(type(value) not in (float, int) or not math.isfinite(value) or value <= 0 for value in prices)
                or prices[2] > min(prices[0], prices[3]) or prices[1] < max(prices[0], prices[3])
                or row.get("is_closed") is False or row.get("isClosed") is False
                or historical_bar_close_time(row, "1m") != at + _MINUTE):
            raise ValueError(f"minute_matching_invalid_1m_bar: {at.isoformat()}")
        return {**row, "timestamp": at, "end": at + _MINUTE}

    @staticmethod
    def decision_close(bar):
        opened = session_utc(bar["timestamp"])
        end = historical_bar_close_time(bar, "5m")
        if (opened.minute % 5 or opened.second or opened.microsecond or end != opened + 5 * _MINUTE
                or bar.get("is_closed") is False or bar.get("isClosed") is False):
            raise ValueError(f"minute_matching_invalid_5m_decision_bar: {opened.isoformat()}")
        return end

    def span(self, start, end):
        while start < end:
            yield self.bar(start)
            start += _MINUTE

    @staticmethod
    def bind_signal(owner, signal, close):
        if signal is None:
            return None
        if "_backtestCandidates" in signal:
            primary = {key: value for key, value in signal.items() if key != "_backtestCandidates"}
            return {**MinuteMatching.bind_signal(owner, primary, close), "_backtestCandidates": [
                MinuteMatching.bind_signal(owner, candidate, close) for candidate in signal["_backtestCandidates"]
            ]}
        if not owner._is_entry_signal(signal) or str(signal.get("orderType") or "MKT").upper() not in {"MKT", "MARKET"}:
            raise ValueError("minute_matching_only_supports_market_entries_and_standing_protection")
        contract, expected = _next_open_clock(signal, close)
        if contract is not None and (contract != "exact_next_open.v1" or expected != close.timestamp()):
            raise ValueError("minute_matching_next_open_conflicts_with_decision_close")
        return {**signal, "timestamp": close.isoformat(), "metadata": {**(signal.get("metadata") or {}),
            "nextBarOpenContract": "exact_next_open.v1", "expectedNextBarOpenEpoch": close.timestamp()}}
