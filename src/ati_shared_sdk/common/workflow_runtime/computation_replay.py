"""Bounded, exact continuation for an explicitly supported native feature plan.

A session belongs to one immutable plan and ordered source. Recursive indicator
state lives in the original SDK kernels; formulas retain a bounded row suffix.
Unknown kernels or nonlocal formulas must keep their ordinary batch path.
"""
from __future__ import annotations

import ast
from datetime import datetime
from typing import Any

from .computation_contracts import CompiledComputationPlan

_NATIVE_KERNELS = {'pivot_high_low', 'confirmed_pivot_pools', 'liquidity_sweep', 'online_draw_on_liquidity_feature_set', 'ucb_threshold_by_trend_strength_regime', "lorentzian_classification", "session_time_quantile", "keltner_channels", "linear_regression", "wavetrend", "bullish_bearish_candle_volume_ratio", "weighted_quadratic_regression", "cci", "relative_volume", "bollinger_bands", "rolling_in_range_ratio", "wma", "hma", "rolling_stddev", "rolling_zscore", "rolling_mean", "rolling_median", "rolling_quantile", "rolling_percentile_rank", "pine_atr", "obv", "adx", "ema", "macd", "rsi", "sma", "atr", "session_vwap", "intraday_noise_area", "decimal_scale", "autocorrelation_common_mean_v1",
                   "variance_ratio_population_v1", "hurst_dfa1_returns_v1", "us_cash_session_ohlc", "us_cash_prior_session_poc"}


def formula_replay_history(tree: ast.AST) -> int:
    """Include both the window and a lag on its result (mean(20)[-1])."""
    history = max((formula_replay_history(child) for child in ast.iter_child_nodes(tree)), default=0)
    if (isinstance(tree, ast.Call) and isinstance(tree.func, ast.Name)
            and tree.func.id in {"highest", "lowest", "rolling_mean", "rolling_sum"}
            and len(tree.args) == 2 and isinstance(tree.args[1], ast.Constant)):
        history += max(int(tree.args[1].value) - 1, 0)
    if (isinstance(tree, ast.Subscript) and isinstance(tree.slice, ast.UnaryOp)
            and isinstance(tree.slice.operand, ast.Constant)):
        history += int(tree.slice.operand.value)
    return history


def computation_replay_context_rows(plan: CompiledComputationPlan) -> int:
    return max(1, max((
        max(item.required_history.bar_warmup, formula_replay_history(item.formula_tree))
        for item in plan.computations if item.kind == "formula"
    ), default=0))


def supports_computation_replay(plan: CompiledComputationPlan) -> bool:
    from ..strategy_semantics.indicator_kernels.causal_components import CAUSAL_REPLAY_VERSIONS
    feature_input = plan.source_version == "computation_transform.v1"
    available_features: set[str] = set()
    for item in plan.computations:
        if item.condition.condition_type != "always":
            return False
        if item.kind == "indicator":
            if ((item.implementation_name, item.implementation_version) not in CAUSAL_REPLAY_VERSIONS
                    and (item.implementation_name not in _NATIVE_KERNELS or item.implementation_version != "1.0.0")
                    or any(not (ref.startswith("source." if feature_input else "bar.")
                                 or (ref.startswith("feature.")
                                     and ref.split(".", 1)[1] in available_features))
                           for port in item.inputs.values() for ref in port.refs)):
                return False
            if item.implementation_name == "session_time_quantile" and item.inputs["timestamp"].refs != (("source.timestamp" if feature_input else "bar.timestamp"),):
                return False
            if item.implementation_name in {"atr", "keltner_channels"} and item.inputs["timestamp"].refs != ("bar.timestamp",):
                return False
        elif item.kind == "formula":
            if item.formula_tree is None:
                return False
            if item.required_history.has_calendar_windows or item.required_history.bar_warmup > 64:
                return False
            # The compiler resolves all series dependencies. Previous computed
            # aliases are restored before each later formula, so fixed windows
            # over derived features retain their exact original warmup values.
            for part in ast.walk(item.formula_tree):
                if isinstance(part, ast.Call):
                    if isinstance(part.func, ast.Name) and part.func.id in {
                        "min", "max", "abs", "round", "count_true", "ln", "log",
                    }:
                        continue
                    if (not isinstance(part.func, ast.Name)
                            or part.func.id not in {"highest", "lowest", "rolling_mean", "rolling_sum"}
                            or len(part.args) != 2 or part.keywords
                            or not isinstance(part.args[1], ast.Constant)
                            or type(part.args[1].value) is not int
                            or not 1 <= part.args[1].value <= 64):
                        return False
                if isinstance(part, ast.Name) and part.id in {"barIndex", "index"}:
                    return False
                if isinstance(part, ast.Subscript):
                    value = part.slice
                    if not (isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub)
                            and isinstance(value.operand, ast.Constant)
                            and type(value.operand.value) is int and 1 <= value.operand.value <= 64):
                        return False
            if formula_replay_history(item.formula_tree) > 64:
                return False
        else:
            return False
        available_features.update(item.outputs.values())
    return True


def replay_timestamp(row: dict[str, Any]) -> datetime:
    value = row.get("timestamp") or row.get("time") or row.get("end")
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("computation_replay_timestamp_invalid")
    return stamp

