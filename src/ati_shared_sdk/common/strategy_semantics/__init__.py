"""Shared deterministic strategy semantics.

This package contains pure calculation helpers that must behave identically
across Studio simulation, Studio backtest, workflow runtime, and local runners.
"""

from .indicators import (
    adx_series,
    atr_series,
    hma_series,
    infer_interval_seconds_from_timestamps,
    percentile_linear,
    rsi_series,
    wma_series,
)
from .basic_signal_rules import evaluate_basic_signal_rule
from .ae_smf import (
    AeSmfEvaluation,
    evaluate_ae_smf_liquidity_sweep,
    supports_ae_smf_semantics,
)
from .quadratic_projection import (
    QuadraticProjectionEvaluation,
    evaluate_quadratic_projection_signals,
    supports_quadratic_projection_semantics,
    weighted_quadratic_projection,
)
from .tension_flow_bos import (
    TensionFlowBosEvaluation,
    evaluate_tension_flow_bos_signals,
    supports_tension_flow_bos_semantics,
)
from .trend_context import (
    TrendBiasContext,
    TrendBiasPoint,
    compute_trend_bias_series,
    latest_trend_at_or_before,
    trend_bias_context_at,
)
from .combined_rsi_pivot import (
    emit_combined_rsi_pivot_reversal_signals,
    evaluate_combined_rsi_pivot_reversal,
)
from .trendtracker import emit_trendtracker_state_machine_signals
from .volatility_range_gate import evaluate_volatility_range_gate
from .live_guardrails import (
    evaluate_live_entry_guardrails,
    next_allowed_window_start,
    parse_allowed_windows,
    resolve_spread_ticks,
    resolve_total_depth,
)
from .signal_rule_engine_dsl import (
    DSL_VERSION,
    DSL_V2_VERSION,
    DSL_V3_VERSION,
    SUPPORTED_DSL_VERSIONS,
    SIGNAL_RULE_ENGINE_DSL_OPERATORS,
    SignalRuleEngineDslError,
    SignalRuleEngineEvaluation,
    compile_signal_rule_engine_config,
    evaluate_signal_rule_engine_vectorized,
    evaluate_signal_rule_engine_feature_sets_vectorized,
)
from .state_machine import compile_state_machine_config, scan_state_machine
from .asof_join import causal_asof_join
from .multi_asset import (
    MULTI_ASSET_ALIGN_VERSION,
    ROLLING_STATISTICS_VERSION,
    SYNTHETIC_SPREAD_VERSION,
    causal_multi_asset_align,
    compute_rolling_statistics,
    compute_synthetic_spread,
)
from .market_regime import (
    MARKET_REGIME_VALUES,
    MARKET_REGIME_VERSION,
    TREND_DIRECTION_VALUES,
    CompiledMarketRegimeConfig,
    MarketRegimeError,
    MarketRegimeEvaluation,
    compile_market_regime_config,
    evaluate_market_regime_series,
)
from .price_distribution import PriceDistributionError
from .volume_profile import (
    VOLUME_PROFILE_DIAGNOSTICS,
    VOLUME_PROFILE_OUTPUTS,
    VOLUME_PROFILE_VERSION,
    CompiledVolumeProfileSpec,
    VolumeProfileEvaluation,
    compile_volume_profile_config,
    evaluate_volume_profile,
)

__all__ = [
    "TrendBiasContext",
    "TrendBiasPoint",
    "AeSmfEvaluation",
    "QuadraticProjectionEvaluation",
    "TensionFlowBosEvaluation",
    "DSL_VERSION",
    "DSL_V2_VERSION",
    "DSL_V3_VERSION",
    "SUPPORTED_DSL_VERSIONS",
    "SIGNAL_RULE_ENGINE_DSL_OPERATORS",
    "SignalRuleEngineDslError",
    "SignalRuleEngineEvaluation",
    "adx_series",
    "atr_series",
    "compute_trend_bias_series",
    "emit_combined_rsi_pivot_reversal_signals",
    "emit_trendtracker_state_machine_signals",
    "evaluate_basic_signal_rule",
    "evaluate_ae_smf_liquidity_sweep",
    "evaluate_combined_rsi_pivot_reversal",
    "evaluate_live_entry_guardrails",
    "evaluate_quadratic_projection_signals",
    "evaluate_tension_flow_bos_signals",
    "compile_signal_rule_engine_config",
    "evaluate_signal_rule_engine_vectorized",
    "evaluate_signal_rule_engine_feature_sets_vectorized",
    "compile_state_machine_config",
    "scan_state_machine",
    "causal_asof_join",
    "causal_multi_asset_align",
    "compute_rolling_statistics",
    "compute_synthetic_spread",
    "MULTI_ASSET_ALIGN_VERSION",
    "ROLLING_STATISTICS_VERSION",
    "SYNTHETIC_SPREAD_VERSION",
    "MARKET_REGIME_VALUES",
    "MARKET_REGIME_VERSION",
    "TREND_DIRECTION_VALUES",
    "CompiledMarketRegimeConfig",
    "MarketRegimeError",
    "MarketRegimeEvaluation",
    "compile_market_regime_config",
    "evaluate_market_regime_series",
    "evaluate_volatility_range_gate",
    "hma_series",
    "infer_interval_seconds_from_timestamps",
    "latest_trend_at_or_before",
    "percentile_linear",
    "next_allowed_window_start",
    "parse_allowed_windows",
    "resolve_spread_ticks",
    "resolve_total_depth",
    "rsi_series",
    "supports_ae_smf_semantics",
    "supports_quadratic_projection_semantics",
    "weighted_quadratic_projection",
    "supports_tension_flow_bos_semantics",
    "trend_bias_context_at",
    "wma_series",
    "PriceDistributionError",
    "VOLUME_PROFILE_DIAGNOSTICS",
    "VOLUME_PROFILE_OUTPUTS",
    "VOLUME_PROFILE_VERSION",
    "CompiledVolumeProfileSpec",
    "VolumeProfileEvaluation",
    "compile_volume_profile_config",
    "evaluate_volume_profile",
]
