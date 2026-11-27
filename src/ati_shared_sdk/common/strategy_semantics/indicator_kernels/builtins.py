"""Explicit built-in registration list.

Adding a new indicator changes this list and the indicator's own module only;
the compiler and Workflow engine remain unaware of implementation names.
"""

from .adx import KERNEL as ADX
from .atr import KERNEL as ATR
from .pine_atr import KERNEL as PINE_ATR
from .obv import KERNEL as OBV
from .bollinger_bands import KERNEL as BOLLINGER_BANDS
from .candle_volume_ratio import KERNEL as CANDLE_VOLUME_RATIO
from .cash_session import PRIOR_SESSION_POC, SESSION_OHLC
from .cci import KERNEL as CCI
from .confirmed_pivot_pools import KERNEL as CONFIRMED_PIVOT_POOLS
from .decimal_scale import KERNEL as DECIMAL_SCALE
from .dmi import KERNEL as DMI
from .ema import KERNEL as EMA
from .hma import KERNEL as HMA
from .intraday_noise_area import KERNEL as INTRADAY_NOISE_AREA
from .keltner_channels import KERNEL as KELTNER_CHANNELS
from .linear_regression import KERNEL as LINEAR_REGRESSION
from .liquidity_sweep import KERNEL as LIQUIDITY_SWEEP
from .lorentzian_classification import KERNEL as LORENTZIAN_CLASSIFICATION
from .macd import KERNEL as MACD
from .online_draw_on_liquidity import KERNEL as ONLINE_DRAW_ON_LIQUIDITY
from .pivot_high_low import KERNEL as PIVOT_HIGH_LOW
from .relative_volume import KERNEL as RELATIVE_VOLUME
from .rolling_mean import KERNEL as ROLLING_MEAN
from .rolling_in_range_ratio import KERNEL as ROLLING_IN_RANGE_RATIO
from .rolling_median import KERNEL as ROLLING_MEDIAN
from .rolling_percentile_rank import KERNEL as ROLLING_PERCENTILE_RANK
from .rolling_quantile import KERNEL as ROLLING_QUANTILE
from .rolling_stddev import KERNEL as ROLLING_STDDEV
from .rolling_zscore import KERNEL as ROLLING_ZSCORE
from .rsi import KERNEL as RSI
from .session_vwap import KERNEL as SESSION_VWAP
from .session_time_quantile import KERNEL as SESSION_TIME_QUANTILE
from .sma import KERNEL as SMA
from .ucb_regime_threshold import KERNEL as UCB_REGIME_THRESHOLD
from .wavetrend import KERNEL as WAVETREND
from .weighted_quadratic_regression import KERNEL as WEIGHTED_QUADRATIC_REGRESSION
from .wma import KERNEL as WMA
from .regime import KERNELS as REGIME_KERNELS


from .causal_components import CAUSAL_COMPONENT_KERNELS

BUILTIN_INDICATOR_KERNELS = (
    ATR,
    PINE_ATR,
    OBV,
    CANDLE_VOLUME_RATIO,
    EMA,
    SESSION_VWAP,
    SESSION_OHLC,
    PRIOR_SESSION_POC,
    LINEAR_REGRESSION,
    WEIGHTED_QUADRATIC_REGRESSION,
    DECIMAL_SCALE,
    RSI,
    CCI,
    ADX,
    DMI,
    SMA,
    WMA,
    MACD,
    BOLLINGER_BANDS,
    KELTNER_CHANNELS,
    RELATIVE_VOLUME,
    WAVETREND,
    LORENTZIAN_CLASSIFICATION,
    PIVOT_HIGH_LOW,
    CONFIRMED_PIVOT_POOLS,
    LIQUIDITY_SWEEP,
    ONLINE_DRAW_ON_LIQUIDITY,
    UCB_REGIME_THRESHOLD,
    ROLLING_MEAN,
    ROLLING_IN_RANGE_RATIO,
    ROLLING_STDDEV,
    ROLLING_ZSCORE,
    ROLLING_MEDIAN,
    ROLLING_QUANTILE,
    ROLLING_PERCENTILE_RANK,
    SESSION_TIME_QUANTILE,
    HMA,
    INTRADAY_NOISE_AREA,
    *REGIME_KERNELS,
    *CAUSAL_COMPONENT_KERNELS,
)


__all__ = ["BUILTIN_INDICATOR_KERNELS"]

