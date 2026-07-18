"""Market data utilities shared across services."""

from .aggregation import (
    accumulate_ohlcv,
    aggregate_bars,
    aggregate_records,
    ensure_utc_datetime,
    finalise_bucket,
    floor_timestamp,
    IntervalSpec,
    MinuteBarAggregator,
    merge_partial_bucket,
    normalize_interval_token,
    resolve_interval_spec,
    SUPPORTED_INTERVAL_TOKENS,
    start_bucket,
)
_LAZY_EXPORTS = {
    "MarketDataSubscriptionBootstrapper": (".bootstrap", "MarketDataSubscriptionBootstrapper"),
    "RetryPolicy": (".bootstrap", "RetryPolicy"),
    "SubscriptionEnsureResult": (".bootstrap", "SubscriptionEnsureResult"),
    "SubscriptionReleaseResult": (".bootstrap", "SubscriptionReleaseResult"),
    "aggregate_records": (".aggregation", "aggregate_records"),
    "floor_timestamp": (".aggregation", "floor_timestamp"),
}

def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    module_name, attr = target
    from importlib import import_module
    mod = import_module(module_name, package=__name__)
    value = getattr(mod, attr)
    globals()[name] = value
    return value

__all__ = [
    "accumulate_ohlcv",
    "aggregate_bars",
    "aggregate_records",
    "ensure_utc_datetime",
    "finalise_bucket",
    "floor_timestamp",
    "IntervalSpec",
    "MarketDataSubscriptionBootstrapper",
    "MinuteBarAggregator",
    "normalize_interval_token",
    "resolve_interval_spec",
    "RetryPolicy",
    "SUPPORTED_INTERVAL_TOKENS",
    "SubscriptionEnsureResult",
    "SubscriptionReleaseResult",
    "merge_partial_bucket",
    "start_bucket",
]
