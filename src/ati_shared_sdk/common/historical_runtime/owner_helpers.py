"""Historical context helpers shared unchanged by Cloud and isolated replay."""
from __future__ import annotations
import copy
import re
from datetime import UTC, datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo
from .warmup import estimate_history_ee_atr_series as estimate_ee_atr_series
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
_BACKTEST_MARKET_ZONE = ZoneInfo("America/New_York")
_RunState = Any
StudioBacktestRunCreateRequest = Any

def normalize_utc_datetime(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

class HistoricalOwnerHelpers:
    @staticmethod
    def _record_terminal_equity(
        state: _RunState, bar: Mapping[str, Any], cash: float, equity_peak: float,
    ) -> float:
        # Replay samples the last bar before the boundary liquidation. Replace
        # that mark with settled cash so fees/slippage also reach daily PnL and
        # downstream research statistics, without adding a synthetic session.
        timestamp = bar["timestamp"]
        if getattr(state, "session_equity", None) is not None:
            state.session_equity.settle_terminal(
                bar, cash=cash, trades=state.trades[state.session_equity.trade_count:],
            )
        if getattr(state, "data_day_equity", None) is not None:
            state.data_day_equity.settle_terminal(bar, cash=cash)
        equity_peak = max(equity_peak, cash)
        drawdown = equity_peak - cash
        state.max_drawdown = max(state.max_drawdown, drawdown)
        if equity_peak > 0:
            state.max_drawdown_pct = max(state.max_drawdown_pct, drawdown / equity_peak)
        state.daily_equity[normalize_utc_datetime(timestamp).astimezone(_BACKTEST_MARKET_ZONE).date().isoformat()] = cash
        settlement_time = state.trades[-1].exit_time if state.trades else timestamp
        state.account_equity_path.append({"timestamp": settlement_time.isoformat(), "equity": cash})
        for curve, value in ((state.equity_curve, cash), (state.drawdown_curve, drawdown)):
            point = {"time": timestamp.isoformat(), "value": value}
            if curve and curve[-1]["time"] == point["time"]:
                curve[-1] = point
            else:
                curve.append(point)
        return equity_peak

    def _estimate_atr_series(self, bars: list[dict[str, Any]], ee_spec: ExitEngineSpec) -> list[float | None]:
        return estimate_ee_atr_series(bars, ee_spec)

    @staticmethod
    def _entry_ee_atr(
        atr_values: list[float | None] | None,
        index: int,
        fill_model: str,
    ) -> float | None:
        if atr_values is None:
            return None
        atr_index = index - 1 if fill_model == "next_bar_open" else index
        if atr_index < 0 or atr_index >= len(atr_values):
            return None
        return atr_values[atr_index]

    @staticmethod
    def _timeframe_seconds(timeframe: str) -> int:
        text = str(timeframe or "").strip().lower()
        if text.startswith("bar_"):
            text = text[4:]
        match = re.fullmatch(r"(\d+)(s|m|h|d)", text)
        if not match:
            return 60
        value = max(int(match.group(1)), 1)
        unit = match.group(2)
        if unit == "s":
            return value
        if unit == "m":
            return value * 60
        if unit == "h":
            return value * 3600
        return value * 86400

    @staticmethod
    def _signal_log_context(signals: list[Mapping[str, Any] | None]) -> dict[str, Any]:
        signal_count = 0
        replay_sources: dict[str, int] = {}
        for signal in signals:
            if not isinstance(signal, Mapping):
                continue
            signal_count += 1
            source = str(signal.get("replaySource") or signal.get("source") or "").strip()
            if source:
                replay_sources[source] = replay_sources.get(source, 0) + 1
        context: dict[str, Any] = {"bars": len(signals), "signalCount": signal_count}
        if replay_sources:
            context["replaySources"] = replay_sources
        return context

    @staticmethod
    def _coerce_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return normalize_utc_datetime(value)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return normalize_utc_datetime(parsed)

    @staticmethod
    def _effective_entry_order_spec(
        order_spec: Mapping[str, Any],
        request: StudioBacktestRunCreateRequest,
    ) -> dict[str, Any]:
        """Align the shared order lifecycle with the requested backtest fill model."""
        resolved = copy.deepcopy(dict(order_spec))
        defaults = resolved.get("defaults")
        defaults_mapping = dict(defaults) if isinstance(defaults, Mapping) else {}
        has_explicit_type = bool(
            str(resolved.get("orderType") or defaults_mapping.get("orderType") or "").strip()
        )
        if request.execution.fill_model.type in {"next_bar_open", "bar_close"} and not has_explicit_type:
            defaults_mapping["orderType"] = "MKT"
            resolved["defaults"] = defaults_mapping
        return resolved

