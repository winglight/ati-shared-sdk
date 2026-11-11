"""Configuration primitives for the Market Data service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
import math
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from ati_shared_sdk.common.env_shared import parse_env_file

__all__ = [
    "MarketDataApiSettings",
    "MarketDataServiceSettings",
    "MarketDataPersistenceSettings",
    "MarketDataSubscription",
    "load_market_data_api_settings",
    "load_market_data_settings",
    "load_market_data_example_defaults",
    "MARKET_CHANNEL_ENV_VARS",
]


_MARKET_DATA_ENV_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "market_data_service.env.example"
)


MARKET_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "MARKET_DATA_REDIS_CHANNEL_PREFIX",
    "MARKET_DATA_REDIS_DOM_CHANNEL",
    "MARKET_DATA_REDIS_TICKER_CHANNEL",
    "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL",
    "MARKET_DATA_REDIS_BAR_CHANNEL",
)


_MARKET_DATA_API_BASELINE: Mapping[str, object] = {
    "app_name": "Market Data Service",
    "version": "0.1.0",
    "debug": False,
    "docs_url": "/docs",
    "redoc_url": "/docs",
    "openapi_url": "/openapi.json",
    "request_id_header": "X-Request-ID",
    "default_timeframe": "bar_1s",
    "cors_enabled": False,
    "cors_allow_origins": tuple(),
    "cors_allow_methods": tuple(),
    "cors_allow_headers": tuple(),
    "service_registry_enabled": True,
    "service_registry_name": "market-data",
    "service_registry_scheme": "http",
    "service_registry_host": "127.0.0.1",
    "service_registry_port": 8102,
    "service_registry_url": None,
    "service_registry_key": "services:registry",
    "service_registry_heartbeat": 30.0,
    "service_registry_registration_attempts": 10,
    "service_registry_restart_mode": None,
    "service_registry_docker_container": None,
    "service_registry_docker_host": None,
    "ib_connection_required": True,
    "ib_connection_timeout": 30.0,
    "ib_connection_retry_attempts": 3,
    "ib_connection_retry_delay": 2.0,
    "ib_historical_timeout_seconds": 300.0,
    "ib_historical_concurrency": 2,
    "allow_degraded_mode": False,
}


_MARKET_DATA_PERSISTENCE_BASELINE: Mapping[str, object] = {
    "enabled": False,
    "base_path": "data/market-data",
    "bars_subdirectory": None,
    "dom_subdirectory": "dom",
    "dom_metrics_subdirectory": "dom_metrics",
    "flush_interval_seconds": 5.0,
    "max_batch_size": 200,
    "max_queue_size": 1000,
    "bar_partition_columns": ("symbol", "date"),
    "dom_partition_columns": ("symbol", "date"),
    "dom_metrics_partition_columns": ("symbol", "date"),
    "max_bar_writer_cache_size": 64,
    "max_dom_writer_cache_size": 64,
    "max_dom_metrics_writer_cache_size": 64,
    "writer_idle_seconds": 600.0,
}


_MARKET_DATA_SERVICE_BASELINE: Mapping[str, object] = {
    "redis_dom_channel": "market.dom",
    "redis_ticker_channel": "market.ticker",
    "redis_latest_price_channel": "market.price.latest",
    "redis_bar_channel": "market.bar",
    "redis_channel_prefix": "",
    "redis_bar_cache_cap": 1000,
    "redis_bar_cache_multiplier": 1.0,
    "redis_bar_cache_max_records": 1000,
    "redis_dom_snapshot_window": 1,
    "redis_dom_metrics_window": 100,
    "redis_cache_ttl_seconds": 604800,
    "redis_dom_cache_ttl_seconds": 120,
    "redis_dom_metrics_cache_ttl_seconds": 3600,
    "default_depth_rows": 10,
    "max_concurrent_dom_streams": 3,
    "dom_throttle_seconds": 0.0,
    "price_throttle_seconds": 0.0,
    "bar_throttle_seconds": 0.0,
    "max_in_memory_bars": 10000,
    "auto_restart": True,
    "restart_delay_seconds": 3.0,
    "stream_watchdog_interval": 5.0,
    "stream_watchdog_timeout": 30.0,
    "stream_watchdog_restart_threshold": 0,
    "stream_watchdog_stale_restart_after_seconds": 600.0,
    "stream_watchdog_stale_restart_cooldown_seconds": 1800.0,
    "stream_watchdog_stale_restart_disabled_symbols": ("IBKR",),
    "latest_price_max_delay_seconds": 60.0,
    "websocket_owner_ttl_seconds": 90.0,
    "bootstrap_retry_delay_seconds": 15.0,
    "service_self_restart_enabled": False,
    "service_self_restart_cooldown_seconds": 21600.0,
    "service_self_restart_url": None,
    "broker_runner_restart_enabled": True,
    "broker_runner_restart_cooldown_seconds": 600.0,
    "broker_runner_restart_url": None,
    "default_bar_size": "1 min",
    "default_bar_duration": "1 D",
    "default_bar_what_to_show": "TRADES",
    "default_bar_use_rth": True,
    "default_stock_exchange": "SMART",
    "default_stock_currency": "USD",
    "default_forex_exchange": "IDEALPRO",
    "default_forex_currency": "USD",
    "default_future_exchange": "CME",
    "default_future_currency": "USD",
    "default_index_exchange": "CBOE",
    "default_index_currency": "USD",
    "price_normalization_rules": {},
    "persistence": _MARKET_DATA_PERSISTENCE_BASELINE,
    "service_registry_restart_mode": None,
    "service_registry_docker_container": None,
    "service_registry_docker_host": None,
    "ib_connection_required": True,
    "ib_connection_timeout": 30.0,
    "ib_connection_retry_attempts": 3,
    "ib_connection_retry_delay": 2.0,
    "allow_degraded_mode": False,
    "ib_healthcheck_interval_seconds": 60.0,
    "ib_healthcheck_failure_threshold": 3,
    "ib_healthcheck_alert_cooldown_seconds": 3600.0,
    "ib_restart_url": None,
    "ib_restart_docker_container": "ib-gateway",
    "ib_restart_docker_host": None,
    "ib_restart_timeout_seconds": 360.0,
    "ib_restart_post_restart_grace_seconds": 20.0,
    "passive_config_ttl_seconds": 3600.0,
}


@lru_cache()
def _load_market_data_env_defaults() -> Mapping[str, str]:
    if _MARKET_DATA_ENV_PATH.exists():
        return parse_env_file(_MARKET_DATA_ENV_PATH)

    return {
        "MARKET_DATA_APP_NAME": "Market Data Service",
        "MARKET_DATA_APP_VERSION": "0.1.0",
        "MARKET_DATA_APP_DEBUG": "false",
        "MARKET_DATA_DOCS_URL": "/docs",
        "MARKET_DATA_REDOC_URL": "/docs",
        "MARKET_DATA_OPENAPI_URL": "/openapi.json",
        "MARKET_DATA_REQUEST_ID_HEADER": "X-Request-ID",
        "MARKET_DATA_DEFAULT_TIMEFRAME": "bar_1s",
        "MARKET_DATA_CORS_ENABLED": "false",
        "MARKET_DATA_CORS_ALLOW_ORIGINS": "",
        "MARKET_DATA_CORS_ALLOW_METHODS": "",
        "MARKET_DATA_CORS_ALLOW_HEADERS": "",
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": "",
        "MARKET_DATA_REDIS_DOM_CHANNEL": "market.dom",
        "MARKET_DATA_REDIS_TICKER_CHANNEL": "market.ticker",
        "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL": "market.price.latest",
        "MARKET_DATA_REDIS_BAR_CHANNEL": "market.bar",
        "MARKET_DATA_REDIS_DOM_SNAPSHOT_WINDOW": "1",
        "MARKET_DATA_REDIS_DOM_METRICS_WINDOW": "100",
        "MARKET_DATA_REDIS_CACHE_TTL_SECONDS": "604800",
        "MARKET_DATA_REDIS_DOM_CACHE_TTL_SECONDS": "120",
        "MARKET_DATA_REDIS_DOM_METRICS_CACHE_TTL_SECONDS": "3600",
        "MARKET_DATA_REDIS_BAR_CACHE_CAP": "1000",
        "MARKET_DATA_REDIS_BAR_CACHE_MAX_RECORDS": "1000",
        "MARKET_DATA_DEFAULT_DEPTH_ROWS": "10",
        "MARKET_DATA_MAX_CONCURRENT_DOM_STREAMS": "3",
        "MARKET_DATA_DOM_THROTTLE_SECONDS": "0.0",
        "MARKET_DATA_PRICE_THROTTLE_SECONDS": "0.0",
        "MARKET_DATA_BAR_THROTTLE_SECONDS": "0.0",
        "MARKET_DATA_MAX_IN_MEMORY_BARS": "10000",
        "MARKET_DATA_MAX_IN_MEMORY_BAR_RECORDS": "10000",
        "MARKET_DATA_AUTO_RESTART": "true",
        "MARKET_DATA_RESTART_DELAY_SECONDS": "3.0",
        "MARKET_DATA_STREAM_WATCHDOG_INTERVAL": "5.0",
        "MARKET_DATA_STREAM_WATCHDOG_TIMEOUT": "30.0",
        "MARKET_DATA_STREAM_WATCHDOG_RESTART_THRESHOLD": "0",
        "MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_AFTER_SECONDS": "600.0",
        "MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_COOLDOWN_SECONDS": "1800.0",
        "MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_DISABLED_SYMBOLS": "IBKR",
        "MARKET_DATA_LATEST_PRICE_MAX_DELAY_SECONDS": "60.0",
        "MARKET_DATA_WEBSOCKET_OWNER_TTL_SECONDS": "90.0",
        "MARKET_DATA_SERVICE_SELF_RESTART_ENABLED": "false",
        "MARKET_DATA_SERVICE_SELF_RESTART_COOLDOWN_SECONDS": "300.0",
        "MARKET_DATA_SERVICE_SELF_RESTART_URL": "",
        "MARKET_DATA_DEFAULT_BAR_SIZE": "1 min",
        "MARKET_DATA_DEFAULT_BAR_DURATION": "1 D",
        "MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW": "TRADES",
        "MARKET_DATA_DEFAULT_BAR_USE_RTH": "true",
        "MARKET_DATA_DEFAULT_STOCK_EXCHANGE": "SMART",
        "MARKET_DATA_DEFAULT_STOCK_CURRENCY": "USD",
        "MARKET_DATA_DEFAULT_FOREX_EXCHANGE": "IDEALPRO",
        "MARKET_DATA_DEFAULT_FOREX_CURRENCY": "USD",
        "MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": "CME",
        "MARKET_DATA_DEFAULT_FUTURE_CURRENCY": "USD",
        "MARKET_DATA_DEFAULT_INDEX_EXCHANGE": "CBOE",
        "MARKET_DATA_DEFAULT_INDEX_CURRENCY": "USD",
        "MARKET_DATA_PERSISTENCE_ENABLED": "false",
        "MARKET_DATA_PERSISTENCE_BASE_PATH": "data/market-data",
        "MARKET_DATA_PERSISTENCE_BARS_SUBDIR": "",
        "MARKET_DATA_PERSISTENCE_DOM_SUBDIR": "dom",
        "MARKET_DATA_PERSISTENCE_DOM_METRICS_SUBDIR": "dom_metrics",
        "MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS": "5.0",
        "MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE": "200",
        "MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE": "1000",
        "MARKET_DATA_PERSISTENCE_BAR_PARTITION_COLUMNS": "symbol,date",
        "MARKET_DATA_PERSISTENCE_DOM_PARTITION_COLUMNS": "symbol,date",
        "MARKET_DATA_PERSISTENCE_DOM_METRICS_PARTITION_COLUMNS": "symbol,date",
        "MARKET_DATA_PERSISTENCE_MAX_BAR_WRITER_CACHE_SIZE": "64",
        "MARKET_DATA_PERSISTENCE_MAX_DOM_WRITER_CACHE_SIZE": "64",
        "MARKET_DATA_PERSISTENCE_MAX_DOM_METRICS_WRITER_CACHE_SIZE": "64",
        "MARKET_DATA_PERSISTENCE_WRITER_IDLE_SECONDS": "600.0",
        "MARKET_DATA_SERVICE_REGISTRY_ENABLED": "true",
        "MARKET_DATA_SERVICE_REGISTRY_NAME": "market-data",
        "MARKET_DATA_SERVICE_REGISTRY_SCHEME": "http",
        "MARKET_DATA_SERVICE_REGISTRY_HOST": "127.0.0.1",
        "MARKET_DATA_SERVICE_REGISTRY_PORT": "8102",
        "MARKET_DATA_SERVICE_REGISTRY_URL": "",
        "MARKET_DATA_SERVICE_REGISTRY_KEY": "services:registry",
        "MARKET_DATA_SERVICE_REGISTRY_HEARTBEAT": "30.0",
        "MARKET_DATA_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": "10",
        "MARKET_DATA_SERVICE_REGISTRY_RESTART_MODE": "",
        "MARKET_DATA_SERVICE_REGISTRY_DOCKER_CONTAINER": "",
        "MARKET_DATA_SERVICE_REGISTRY_DOCKER_HOST": "",
        "MARKET_DATA_PRICE_NORMALIZATION_RULES": "",
        "MARKET_DATA_IB_CONNECTION_REQUIRED": "true",
        "MARKET_DATA_IB_CONNECTION_TIMEOUT": "30.0",
        "MARKET_DATA_IB_CONNECTION_RETRY_ATTEMPTS": "3",
        "MARKET_DATA_IB_CONNECTION_RETRY_DELAY": "2.0",
        "MARKET_DATA_IB_HISTORICAL_TIMEOUT_SECONDS": "180.0",
        "MARKET_DATA_IB_HISTORICAL_CONCURRENCY": "2",
        "MARKET_DATA_ALLOW_DEGRADED_MODE": "false",
        "MARKET_DATA_IB_HEALTHCHECK_INTERVAL_SECONDS": "60.0",
        "MARKET_DATA_IB_HEALTHCHECK_FAILURE_THRESHOLD": "3",
        "MARKET_DATA_IB_HEALTHCHECK_ALERT_COOLDOWN_SECONDS": "3600.0",
        "MARKET_DATA_IB_RESTART_URL": "",
        "MARKET_DATA_IB_RESTART_DOCKER_CONTAINER": "ib-gateway",
        "MARKET_DATA_IB_RESTART_DOCKER_HOST": "",
        "MARKET_DATA_IB_RESTART_TIMEOUT_SECONDS": "360.0",
        "MARKET_DATA_IB_RESTART_POST_RESTART_GRACE_SECONDS": "20.0",
        "MARKET_DATA_PASSIVE_CONFIG_TTL_SECONDS": "3600.0",
    }


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _coerce_float(value: str | None, *, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if value is None:
        return tuple()
    return tuple(segment.strip() for segment in value.split(",") if segment.strip())


def _stringify_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    if isinstance(value, Mapping):
        return ",".join(f"{key}={value}" for key, value in value.items())
    return str(value)


def _resolve_market_data_api_settings(
    env: Mapping[str, str], *, defaults: Mapping[str, object]
) -> dict[str, object]:
    app_name = env.get("MARKET_DATA_APP_NAME", defaults["app_name"])
    version = env.get("MARKET_DATA_APP_VERSION", defaults["version"])
    debug = _coerce_bool(env.get("MARKET_DATA_APP_DEBUG"), default=bool(defaults["debug"]))

    docs_default = defaults["docs_url"]
    redoc_default = defaults["redoc_url"]
    docs_url = env.get("MARKET_DATA_DOCS_URL", docs_default or "") or None
    redoc_url = env.get("MARKET_DATA_REDOC_URL", redoc_default or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url

    openapi_url = env.get("MARKET_DATA_OPENAPI_URL", defaults["openapi_url"])
    request_id_header = env.get(
        "MARKET_DATA_REQUEST_ID_HEADER", defaults["request_id_header"]
    )
    default_timeframe = env.get(
        "MARKET_DATA_DEFAULT_TIMEFRAME", defaults["default_timeframe"]
    )

    cors_enabled = _coerce_bool(
        env.get("MARKET_DATA_CORS_ENABLED"), default=bool(defaults["cors_enabled"])
    )
    cors_allow_origins = (
        _split_env_list(env.get("MARKET_DATA_CORS_ALLOW_ORIGINS"))
        or tuple(defaults["cors_allow_origins"])
    )
    cors_allow_methods = (
        _split_env_list(env.get("MARKET_DATA_CORS_ALLOW_METHODS"))
        or tuple(defaults["cors_allow_methods"])
    )
    cors_allow_headers = (
        _split_env_list(env.get("MARKET_DATA_CORS_ALLOW_HEADERS"))
        or tuple(defaults["cors_allow_headers"])
    )

    service_registry_enabled = _coerce_bool(
        env.get("MARKET_DATA_SERVICE_REGISTRY_ENABLED"),
        default=bool(defaults["service_registry_enabled"]),
    )
    service_registry_name = env.get(
        "MARKET_DATA_SERVICE_REGISTRY_NAME", defaults["service_registry_name"]
    )
    service_registry_scheme = env.get(
        "MARKET_DATA_SERVICE_REGISTRY_SCHEME", defaults["service_registry_scheme"]
    )
    service_registry_host = env.get(
        "MARKET_DATA_SERVICE_REGISTRY_HOST", defaults["service_registry_host"]
    )
    service_registry_port = _coerce_int(
        env.get("MARKET_DATA_SERVICE_REGISTRY_PORT"),
        default=int(defaults["service_registry_port"]),
    )
    service_registry_url = (
        env.get("MARKET_DATA_SERVICE_REGISTRY_URL", defaults["service_registry_url"] or "")
        or None
    )
    service_registry_key = env.get(
        "MARKET_DATA_SERVICE_REGISTRY_KEY", defaults["service_registry_key"]
    )
    service_registry_heartbeat = _coerce_float(
        env.get("MARKET_DATA_SERVICE_REGISTRY_HEARTBEAT"),
        default=float(defaults["service_registry_heartbeat"]),
    )
    service_registry_registration_attempts = _coerce_int(
        env.get("MARKET_DATA_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
        default=int(defaults.get("service_registry_registration_attempts", 10)),
    )
    service_registry_restart_mode = (
        env.get(
            "MARKET_DATA_SERVICE_REGISTRY_RESTART_MODE",
            defaults.get("service_registry_restart_mode") or "",
        )
        or None
    )
    service_registry_docker_container = (
        env.get(
            "MARKET_DATA_SERVICE_REGISTRY_DOCKER_CONTAINER",
            defaults.get("service_registry_docker_container") or "",
        )
        or None
    )
    service_registry_docker_host = (
        env.get(
            "MARKET_DATA_SERVICE_REGISTRY_DOCKER_HOST",
            defaults.get("service_registry_docker_host") or "",
        )
        or None
    )

    ib_healthcheck_interval_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_HEALTHCHECK_INTERVAL_SECONDS"),
        default=float(defaults.get("ib_healthcheck_interval_seconds", 60.0)),
    )
    ib_healthcheck_failure_threshold = _coerce_int(
        env.get("MARKET_DATA_IB_HEALTHCHECK_FAILURE_THRESHOLD"),
        default=int(defaults.get("ib_healthcheck_failure_threshold", 3)),
    )
    ib_healthcheck_alert_cooldown_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_HEALTHCHECK_ALERT_COOLDOWN_SECONDS"),
        default=float(defaults.get("ib_healthcheck_alert_cooldown_seconds", 3600.0)),
    )
    ib_restart_url = env.get("MARKET_DATA_IB_RESTART_URL", defaults.get("ib_restart_url"))
    if ib_restart_url:
        ib_restart_url = ib_restart_url.strip()
    else:
        ib_restart_url = None
    ib_restart_docker_container = env.get(
        "MARKET_DATA_IB_RESTART_DOCKER_CONTAINER",
        env.get(
            "SERVICE_WATCHDOG_IB_GATEWAY_CONTAINER",
            defaults.get("ib_restart_docker_container"),
        ),
    )
    if ib_restart_docker_container:
        ib_restart_docker_container = ib_restart_docker_container.strip()
    else:
        ib_restart_docker_container = None
    ib_restart_docker_host = env.get(
        "MARKET_DATA_IB_RESTART_DOCKER_HOST",
        defaults.get("ib_restart_docker_host"),
    )
    if ib_restart_docker_host:
        ib_restart_docker_host = ib_restart_docker_host.strip()
    else:
        ib_restart_docker_host = None
    ib_restart_timeout_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_RESTART_TIMEOUT_SECONDS"),
        default=float(defaults.get("ib_restart_timeout_seconds", 10.0)),
    )
    ib_restart_post_restart_grace_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_RESTART_POST_RESTART_GRACE_SECONDS"),
        default=float(defaults.get("ib_restart_post_restart_grace_seconds", 20.0)),
    )

    # IB connection settings
    ib_connection_required = _coerce_bool(
        env.get("MARKET_DATA_IB_CONNECTION_REQUIRED"),
        default=bool(defaults["ib_connection_required"])
    )
    ib_connection_timeout = _coerce_float(
        env.get("MARKET_DATA_IB_CONNECTION_TIMEOUT"),
        default=float(defaults["ib_connection_timeout"])
    )
    ib_connection_retry_attempts = _coerce_int(
        env.get("MARKET_DATA_IB_CONNECTION_RETRY_ATTEMPTS"),
        default=int(defaults["ib_connection_retry_attempts"])
    )
    ib_connection_retry_delay = _coerce_float(
        env.get("MARKET_DATA_IB_CONNECTION_RETRY_DELAY"),
        default=float(defaults["ib_connection_retry_delay"])
    )
    ib_historical_timeout_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_HISTORICAL_TIMEOUT_SECONDS"),
        default=float(defaults.get("ib_historical_timeout_seconds", 300.0)),
    )
    ib_historical_concurrency = _coerce_int(
        env.get("MARKET_DATA_IB_HISTORICAL_CONCURRENCY"),
        default=int(defaults.get("ib_historical_concurrency", 0) or 0),
    )
    if ib_historical_concurrency < 0:
        ib_historical_concurrency = 0
    allow_degraded_mode = _coerce_bool(
        env.get("MARKET_DATA_ALLOW_DEGRADED_MODE"),
        default=bool(defaults["allow_degraded_mode"])
    )

    return {
        "app_name": app_name,
        "version": version,
        "debug": debug,
        "docs_url": docs_url,
        "redoc_url": redoc_url,
        "openapi_url": openapi_url,
        "request_id_header": request_id_header,
        "default_timeframe": default_timeframe,
        "cors_enabled": cors_enabled,
        "cors_allow_origins": cors_allow_origins,
        "cors_allow_methods": cors_allow_methods,
        "cors_allow_headers": cors_allow_headers,
        "service_registry_enabled": service_registry_enabled,
        "service_registry_name": service_registry_name,
        "service_registry_scheme": service_registry_scheme,
        "service_registry_host": service_registry_host,
        "service_registry_port": service_registry_port,
        "service_registry_url": service_registry_url,
        "service_registry_key": service_registry_key,
        "service_registry_heartbeat": service_registry_heartbeat,
        "service_registry_registration_attempts": service_registry_registration_attempts,
        "service_registry_restart_mode": service_registry_restart_mode,
        "service_registry_docker_container": service_registry_docker_container,
        "service_registry_docker_host": service_registry_docker_host,
        "ib_connection_required": ib_connection_required,
        "ib_connection_timeout": ib_connection_timeout,
        "ib_connection_retry_attempts": ib_connection_retry_attempts,
        "ib_connection_retry_delay": ib_connection_retry_delay,
        "ib_historical_timeout_seconds": ib_historical_timeout_seconds,
        "ib_historical_concurrency": ib_historical_concurrency,
        "allow_degraded_mode": allow_degraded_mode,
        "ib_healthcheck_interval_seconds": ib_healthcheck_interval_seconds,
        "ib_healthcheck_failure_threshold": ib_healthcheck_failure_threshold,
        "ib_healthcheck_alert_cooldown_seconds": ib_healthcheck_alert_cooldown_seconds,
        "ib_restart_url": ib_restart_url,
        "ib_restart_docker_container": ib_restart_docker_container,
        "ib_restart_docker_host": ib_restart_docker_host,
        "ib_restart_timeout_seconds": ib_restart_timeout_seconds,
        "ib_restart_post_restart_grace_seconds": ib_restart_post_restart_grace_seconds,
    }


def _resolve_market_data_persistence_settings(
    env: Mapping[str, str], *, defaults: Mapping[str, object]
) -> dict[str, object]:
    enabled = _coerce_bool(
        env.get("MARKET_DATA_PERSISTENCE_ENABLED"),
        default=bool(defaults["enabled"]),
    )
    base_path = env.get("MARKET_DATA_PERSISTENCE_BASE_PATH", defaults["base_path"])

    bars_subdirectory_raw = env.get(
        "MARKET_DATA_PERSISTENCE_BARS_SUBDIR",
        defaults.get("bars_subdirectory"),
    )
    bars_subdirectory = bars_subdirectory_raw or None

    dom_subdirectory = env.get(
        "MARKET_DATA_PERSISTENCE_DOM_SUBDIR", defaults["dom_subdirectory"]
    )
    dom_metrics_subdirectory = env.get(
        "MARKET_DATA_PERSISTENCE_DOM_METRICS_SUBDIR",
        defaults.get("dom_metrics_subdirectory", "dom_metrics"),
    )

    flush_interval_seconds = _coerce_float(
        env.get("MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS"),
        default=float(defaults["flush_interval_seconds"]),
    )
    max_batch_size = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE"),
        default=int(defaults["max_batch_size"]),
    )
    max_queue_size = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE"),
        default=int(defaults["max_queue_size"]),
    )

    bar_partition_columns = (
        _split_env_list(env.get("MARKET_DATA_PERSISTENCE_BAR_PARTITION_COLUMNS"))
        or tuple(defaults["bar_partition_columns"])
    )
    dom_partition_columns = (
        _split_env_list(env.get("MARKET_DATA_PERSISTENCE_DOM_PARTITION_COLUMNS"))
        or tuple(defaults["dom_partition_columns"])
    )
    dom_metrics_partition_columns = (
        _split_env_list(
            env.get("MARKET_DATA_PERSISTENCE_DOM_METRICS_PARTITION_COLUMNS")
        )
        or tuple(defaults["dom_metrics_partition_columns"])
    )

    max_bar_writer_cache_size = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_BAR_WRITER_CACHE_SIZE"),
        default=int(defaults.get("max_bar_writer_cache_size", 64)),
    )
    max_dom_writer_cache_size = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_DOM_WRITER_CACHE_SIZE"),
        default=int(defaults.get("max_dom_writer_cache_size", 64)),
    )
    max_dom_metrics_writer_cache_size = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_DOM_METRICS_WRITER_CACHE_SIZE"),
        default=int(defaults.get("max_dom_metrics_writer_cache_size", 64)),
    )
    writer_idle_seconds = _coerce_float(
        env.get("MARKET_DATA_PERSISTENCE_WRITER_IDLE_SECONDS"),
        default=float(defaults.get("writer_idle_seconds", 600.0)),
    )

    return {
        "enabled": enabled,
        "base_path": base_path,
        "bars_subdirectory": bars_subdirectory,
        "dom_subdirectory": dom_subdirectory,
        "dom_metrics_subdirectory": dom_metrics_subdirectory,
        "flush_interval_seconds": flush_interval_seconds,
        "max_batch_size": max_batch_size,
        "max_queue_size": max_queue_size,
        "bar_partition_columns": bar_partition_columns,
        "dom_partition_columns": dom_partition_columns,
        "dom_metrics_partition_columns": dom_metrics_partition_columns,
        "max_bar_writer_cache_size": max_bar_writer_cache_size,
        "max_dom_writer_cache_size": max_dom_writer_cache_size,
        "max_dom_metrics_writer_cache_size": max_dom_metrics_writer_cache_size,
        "writer_idle_seconds": writer_idle_seconds,
    }


def _resolve_market_data_service_settings(
    env: Mapping[str, str], *, defaults: Mapping[str, object]
) -> dict[str, object]:
    redis_dom_channel = env.get(
        "MARKET_DATA_REDIS_DOM_CHANNEL", defaults["redis_dom_channel"]
    )
    redis_ticker_channel = env.get(
        "MARKET_DATA_REDIS_TICKER_CHANNEL", defaults["redis_ticker_channel"]
    )
    redis_latest_price_channel = env.get(
        "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL",
        defaults["redis_latest_price_channel"],
    )
    redis_bar_channel = env.get(
        "MARKET_DATA_REDIS_BAR_CHANNEL", defaults["redis_bar_channel"]
    )
    redis_channel_prefix = env.get(
        "MARKET_DATA_REDIS_CHANNEL_PREFIX", defaults["redis_channel_prefix"]
    )
    redis_bar_cache_cap = _coerce_int(
        env.get("MARKET_DATA_REDIS_BAR_CACHE_CAP"),
        default=defaults.get("redis_bar_cache_cap"),
    )
    redis_bar_cache_multiplier = _coerce_float(
        env.get("MARKET_DATA_REDIS_BAR_CACHE_MULTIPLIER"),
        default=float(defaults.get("redis_bar_cache_multiplier", 10.0)),
    )
    redis_bar_cache_max_records = _coerce_int(
        env.get("MARKET_DATA_REDIS_BAR_CACHE_MAX_RECORDS"),
        default=defaults.get("redis_bar_cache_max_records"),
    )
    redis_dom_snapshot_window = _coerce_int(
        env.get("MARKET_DATA_REDIS_DOM_SNAPSHOT_WINDOW"),
        default=int(defaults.get("redis_dom_snapshot_window", 0)),
    )
    redis_dom_metrics_window = _coerce_int(
        env.get("MARKET_DATA_REDIS_DOM_METRICS_WINDOW"),
        default=int(defaults.get("redis_dom_metrics_window", 0)),
    )
    redis_cache_ttl_seconds = _coerce_int(
        env.get("MARKET_DATA_REDIS_CACHE_TTL_SECONDS"),
        default=defaults.get("redis_cache_ttl_seconds", 0),
    )
    redis_dom_cache_ttl_seconds = _coerce_int(
        env.get("MARKET_DATA_REDIS_DOM_CACHE_TTL_SECONDS"),
        default=defaults.get("redis_dom_cache_ttl_seconds", 0),
    )
    redis_dom_metrics_cache_ttl_seconds = _coerce_int(
        env.get("MARKET_DATA_REDIS_DOM_METRICS_CACHE_TTL_SECONDS"),
        default=defaults.get("redis_dom_metrics_cache_ttl_seconds", 0),
    )

    default_depth_rows = _coerce_int(
        env.get("MARKET_DATA_DEFAULT_DEPTH_ROWS"),
        default=int(defaults["default_depth_rows"]),
    )
    max_concurrent_dom_streams = _coerce_int(
        env.get("MARKET_DATA_MAX_CONCURRENT_DOM_STREAMS"),
        default=int(defaults.get("max_concurrent_dom_streams", 0)),
    )
    dom_throttle_seconds = _coerce_float(
        env.get("MARKET_DATA_DOM_THROTTLE_SECONDS"),
        default=float(defaults["dom_throttle_seconds"]),
    )
    price_throttle_seconds = _coerce_float(
        env.get("MARKET_DATA_PRICE_THROTTLE_SECONDS"),
        default=float(defaults["price_throttle_seconds"]),
    )
    bar_throttle_seconds = _coerce_float(
        env.get("MARKET_DATA_BAR_THROTTLE_SECONDS"),
        default=float(defaults["bar_throttle_seconds"]),
    )
    raw_bar_limit = env.get("MARKET_DATA_MAX_IN_MEMORY_BARS") or env.get(
        "MARKET_DATA_MAX_IN_MEMORY_BAR_RECORDS"
    )
    max_in_memory_bars = _coerce_int(
        raw_bar_limit,
        default=int(defaults.get("max_in_memory_bars", 0)),
    )
    auto_restart = _coerce_bool(
        env.get("MARKET_DATA_AUTO_RESTART"), default=bool(defaults["auto_restart"])
    )
    restart_delay_seconds = _coerce_float(
        env.get("MARKET_DATA_RESTART_DELAY_SECONDS"),
        default=float(defaults["restart_delay_seconds"]),
    )
    stream_watchdog_interval = _coerce_float(
        env.get("MARKET_DATA_STREAM_WATCHDOG_INTERVAL"),
        default=float(defaults.get("stream_watchdog_interval", 5.0)),
    )
    stream_watchdog_timeout = _coerce_float(
        env.get("MARKET_DATA_STREAM_WATCHDOG_TIMEOUT"),
        default=float(defaults.get("stream_watchdog_timeout", 30.0)),
    )
    stream_watchdog_restart_threshold = _coerce_int(
        env.get("MARKET_DATA_STREAM_WATCHDOG_RESTART_THRESHOLD"),
        default=int(defaults.get("stream_watchdog_restart_threshold", 6)),
    )
    stream_watchdog_stale_restart_after_seconds = _coerce_float(
        env.get("MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_AFTER_SECONDS"),
        default=float(
            defaults.get("stream_watchdog_stale_restart_after_seconds", 600.0)
        ),
    )
    stream_watchdog_stale_restart_cooldown_seconds = _coerce_float(
        env.get("MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_COOLDOWN_SECONDS"),
        default=float(
            defaults.get("stream_watchdog_stale_restart_cooldown_seconds", 1800.0)
        ),
    )
    stream_watchdog_stale_restart_disabled_symbols = tuple(
        symbol.strip().upper()
        for symbol in _split_env_list(
            env.get("MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_DISABLED_SYMBOLS")
        )
    )
    if (
        not stream_watchdog_stale_restart_disabled_symbols
        and "MARKET_DATA_STREAM_WATCHDOG_STALE_RESTART_DISABLED_SYMBOLS" not in env
    ):
        stream_watchdog_stale_restart_disabled_symbols = tuple(
            str(symbol).strip().upper()
            for symbol in defaults.get(
                "stream_watchdog_stale_restart_disabled_symbols", ()
            )
            if str(symbol).strip()
        )
    latest_price_max_delay_seconds = _coerce_float(
        env.get("MARKET_DATA_LATEST_PRICE_MAX_DELAY_SECONDS"),
        default=float(defaults.get("latest_price_max_delay_seconds", 1.0)),
    )
    websocket_owner_ttl_seconds = _coerce_float(
        env.get("MARKET_DATA_WEBSOCKET_OWNER_TTL_SECONDS"),
        default=float(defaults.get("websocket_owner_ttl_seconds", 90.0)),
    )
    bootstrap_retry_delay_seconds = _coerce_float(
        env.get("MARKET_DATA_BOOTSTRAP_RETRY_DELAY_SECONDS"),
        default=float(defaults.get("bootstrap_retry_delay_seconds", 15.0)),
    )
    service_self_restart_enabled = _coerce_bool(
        env.get("MARKET_DATA_SERVICE_SELF_RESTART_ENABLED"),
        default=bool(defaults.get("service_self_restart_enabled", True)),
    )
    service_self_restart_cooldown_seconds = _coerce_float(
        env.get("MARKET_DATA_SERVICE_SELF_RESTART_COOLDOWN_SECONDS"),
        default=float(defaults.get("service_self_restart_cooldown_seconds", 21600.0)),
    )
    service_self_restart_url = env.get(
        "MARKET_DATA_SERVICE_SELF_RESTART_URL",
        defaults.get("service_self_restart_url"),
    )
    if service_self_restart_url:
        service_self_restart_url = service_self_restart_url.strip()
    else:
        service_self_restart_url = None
    broker_runner_restart_enabled = _coerce_bool(
        env.get("MARKET_DATA_BROKER_RUNNER_RESTART_ENABLED"),
        default=bool(defaults.get("broker_runner_restart_enabled", True)),
    )
    broker_runner_restart_cooldown_seconds = _coerce_float(
        env.get("MARKET_DATA_BROKER_RUNNER_RESTART_COOLDOWN_SECONDS"),
        default=float(defaults.get("broker_runner_restart_cooldown_seconds", 600.0)),
    )
    broker_runner_restart_url = env.get(
        "MARKET_DATA_BROKER_RUNNER_RESTART_URL",
        defaults.get("broker_runner_restart_url"),
    )
    if broker_runner_restart_url:
        broker_runner_restart_url = broker_runner_restart_url.strip()
    else:
        broker_runner_restart_url = None

    default_bar_size = env.get(
        "MARKET_DATA_DEFAULT_BAR_SIZE", defaults["default_bar_size"]
    )
    default_bar_duration = env.get(
        "MARKET_DATA_DEFAULT_BAR_DURATION", defaults["default_bar_duration"]
    )
    default_bar_what_to_show = env.get(
        "MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW",
        defaults["default_bar_what_to_show"],
    )
    default_bar_use_rth = _coerce_bool(
        env.get("MARKET_DATA_DEFAULT_BAR_USE_RTH"),
        default=bool(defaults["default_bar_use_rth"]),
    )

    default_stock_exchange = env.get(
        "MARKET_DATA_DEFAULT_STOCK_EXCHANGE", defaults["default_stock_exchange"]
    )
    default_stock_currency = env.get(
        "MARKET_DATA_DEFAULT_STOCK_CURRENCY", defaults["default_stock_currency"]
    )
    default_forex_exchange = env.get(
        "MARKET_DATA_DEFAULT_FOREX_EXCHANGE", defaults["default_forex_exchange"]
    )
    default_forex_currency = env.get(
        "MARKET_DATA_DEFAULT_FOREX_CURRENCY", defaults["default_forex_currency"]
    )
    default_future_exchange = env.get(
        "MARKET_DATA_DEFAULT_FUTURE_EXCHANGE", defaults["default_future_exchange"]
    )
    default_future_currency = env.get(
        "MARKET_DATA_DEFAULT_FUTURE_CURRENCY", defaults["default_future_currency"]
    )
    default_index_exchange = env.get(
        "MARKET_DATA_DEFAULT_INDEX_EXCHANGE", defaults["default_index_exchange"]
    )
    default_index_currency = env.get(
        "MARKET_DATA_DEFAULT_INDEX_CURRENCY", defaults["default_index_currency"]
    )

    price_normalization_rules = _parse_price_normalization_rules(
        env.get("MARKET_DATA_PRICE_NORMALIZATION_RULES"),
        default=defaults["price_normalization_rules"],
    )

    persistence_defaults = defaults.get("persistence", _MARKET_DATA_PERSISTENCE_BASELINE)
    persistence = _resolve_market_data_persistence_settings(
        env, defaults=persistence_defaults
    )

    service_registry_restart_mode = (
        env.get(
            "MARKET_DATA_SERVICE_REGISTRY_RESTART_MODE",
            defaults.get("service_registry_restart_mode") or "",
        )
        or None
    )
    service_registry_docker_container = (
        env.get(
            "MARKET_DATA_SERVICE_REGISTRY_DOCKER_CONTAINER",
            defaults.get("service_registry_docker_container") or "",
        )
        or None
    )
    service_registry_docker_host = (
        env.get(
            "MARKET_DATA_SERVICE_REGISTRY_DOCKER_HOST",
            defaults.get("service_registry_docker_host") or "",
        )
        or None
    )

    ib_healthcheck_interval_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_HEALTHCHECK_INTERVAL_SECONDS"),
        default=float(defaults.get("ib_healthcheck_interval_seconds", 60.0)),
    )
    ib_healthcheck_failure_threshold = _coerce_int(
        env.get("MARKET_DATA_IB_HEALTHCHECK_FAILURE_THRESHOLD"),
        default=int(defaults.get("ib_healthcheck_failure_threshold", 3)),
    )
    ib_healthcheck_alert_cooldown_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_HEALTHCHECK_ALERT_COOLDOWN_SECONDS"),
        default=float(defaults.get("ib_healthcheck_alert_cooldown_seconds", 3600.0)),
    )
    ib_restart_url = env.get("MARKET_DATA_IB_RESTART_URL", defaults.get("ib_restart_url"))
    if ib_restart_url:
        ib_restart_url = ib_restart_url.strip()
    else:
        ib_restart_url = None
    ib_restart_docker_container = env.get(
        "MARKET_DATA_IB_RESTART_DOCKER_CONTAINER",
        env.get(
            "SERVICE_WATCHDOG_IB_GATEWAY_CONTAINER",
            defaults.get("ib_restart_docker_container"),
        ),
    )
    if ib_restart_docker_container:
        ib_restart_docker_container = ib_restart_docker_container.strip()
    else:
        ib_restart_docker_container = None
    ib_restart_docker_host = env.get(
        "MARKET_DATA_IB_RESTART_DOCKER_HOST",
        defaults.get("ib_restart_docker_host"),
    )
    if ib_restart_docker_host:
        ib_restart_docker_host = ib_restart_docker_host.strip()
    else:
        ib_restart_docker_host = None
    ib_restart_timeout_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_RESTART_TIMEOUT_SECONDS"),
        default=float(defaults.get("ib_restart_timeout_seconds", 10.0)),
    )
    ib_restart_post_restart_grace_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_RESTART_POST_RESTART_GRACE_SECONDS"),
        default=float(defaults.get("ib_restart_post_restart_grace_seconds", 20.0)),
    )

    # IB connection settings
    ib_connection_required = _coerce_bool(
        env.get("MARKET_DATA_IB_CONNECTION_REQUIRED"),
        default=bool(defaults["ib_connection_required"])
    )
    ib_connection_timeout = _coerce_float(
        env.get("MARKET_DATA_IB_CONNECTION_TIMEOUT"),
        default=float(defaults["ib_connection_timeout"])
    )
    ib_connection_retry_attempts = _coerce_int(
        env.get("MARKET_DATA_IB_CONNECTION_RETRY_ATTEMPTS"),
        default=int(defaults["ib_connection_retry_attempts"])
    )
    ib_connection_retry_delay = _coerce_float(
        env.get("MARKET_DATA_IB_CONNECTION_RETRY_DELAY"),
        default=float(defaults["ib_connection_retry_delay"])
    )
    ib_historical_timeout_seconds = _coerce_float(
        env.get("MARKET_DATA_IB_HISTORICAL_TIMEOUT_SECONDS"),
        default=float(defaults.get("ib_historical_timeout_seconds", 300.0)),
    )
    allow_degraded_mode = _coerce_bool(
        env.get("MARKET_DATA_ALLOW_DEGRADED_MODE"),
        default=bool(defaults["allow_degraded_mode"])
    )
    passive_config_ttl_seconds = _coerce_float(
        env.get("MARKET_DATA_PASSIVE_CONFIG_TTL_SECONDS"),
        default=float(defaults.get("passive_config_ttl_seconds", 3600.0)),
    )

    return {
        "redis_dom_channel": redis_dom_channel,
        "redis_ticker_channel": redis_ticker_channel,
        "redis_latest_price_channel": redis_latest_price_channel,
        "redis_bar_channel": redis_bar_channel,
        "redis_channel_prefix": redis_channel_prefix,
        "redis_bar_cache_cap": redis_bar_cache_cap,
        "redis_bar_cache_multiplier": redis_bar_cache_multiplier,
        "redis_bar_cache_max_records": redis_bar_cache_max_records,
        "redis_dom_snapshot_window": redis_dom_snapshot_window,
        "redis_dom_metrics_window": redis_dom_metrics_window,
        "redis_cache_ttl_seconds": redis_cache_ttl_seconds,
        "redis_dom_cache_ttl_seconds": redis_dom_cache_ttl_seconds,
        "redis_dom_metrics_cache_ttl_seconds": redis_dom_metrics_cache_ttl_seconds,
        "default_depth_rows": default_depth_rows,
        "max_concurrent_dom_streams": max_concurrent_dom_streams,
        "dom_throttle_seconds": dom_throttle_seconds,
        "price_throttle_seconds": price_throttle_seconds,
        "bar_throttle_seconds": bar_throttle_seconds,
        "max_in_memory_bars": max_in_memory_bars,
        "auto_restart": auto_restart,
        "restart_delay_seconds": restart_delay_seconds,
        "stream_watchdog_interval": stream_watchdog_interval,
        "stream_watchdog_timeout": stream_watchdog_timeout,
        "stream_watchdog_restart_threshold": stream_watchdog_restart_threshold,
        "stream_watchdog_stale_restart_after_seconds": (
            stream_watchdog_stale_restart_after_seconds
        ),
        "stream_watchdog_stale_restart_cooldown_seconds": (
            stream_watchdog_stale_restart_cooldown_seconds
        ),
        "stream_watchdog_stale_restart_disabled_symbols": (
            stream_watchdog_stale_restart_disabled_symbols
        ),
        "latest_price_max_delay_seconds": latest_price_max_delay_seconds,
        "websocket_owner_ttl_seconds": websocket_owner_ttl_seconds,
        "bootstrap_retry_delay_seconds": bootstrap_retry_delay_seconds,
        "service_self_restart_enabled": service_self_restart_enabled,
        "service_self_restart_cooldown_seconds": service_self_restart_cooldown_seconds,
        "service_self_restart_url": service_self_restart_url,
        "broker_runner_restart_enabled": broker_runner_restart_enabled,
        "broker_runner_restart_cooldown_seconds": broker_runner_restart_cooldown_seconds,
        "broker_runner_restart_url": broker_runner_restart_url,
        "default_bar_size": default_bar_size,
        "default_bar_duration": default_bar_duration,
        "default_bar_what_to_show": default_bar_what_to_show,
        "default_bar_use_rth": default_bar_use_rth,
        "default_stock_exchange": default_stock_exchange,
        "default_stock_currency": default_stock_currency,
        "default_forex_exchange": default_forex_exchange,
        "default_forex_currency": default_forex_currency,
        "default_future_exchange": default_future_exchange,
        "default_future_currency": default_future_currency,
        "default_index_exchange": default_index_exchange,
        "default_index_currency": default_index_currency,
        "price_normalization_rules": price_normalization_rules,
        "persistence": persistence,
        "service_registry_restart_mode": service_registry_restart_mode,
        "service_registry_docker_container": service_registry_docker_container,
        "service_registry_docker_host": service_registry_docker_host,
        "ib_healthcheck_interval_seconds": ib_healthcheck_interval_seconds,
        "ib_healthcheck_failure_threshold": ib_healthcheck_failure_threshold,
        "ib_healthcheck_alert_cooldown_seconds": ib_healthcheck_alert_cooldown_seconds,
        "ib_restart_url": ib_restart_url,
        "ib_restart_docker_container": ib_restart_docker_container,
        "ib_restart_docker_host": ib_restart_docker_host,
        "ib_restart_timeout_seconds": ib_restart_timeout_seconds,
        "ib_restart_post_restart_grace_seconds": ib_restart_post_restart_grace_seconds,
        "ib_connection_required": ib_connection_required,
        "ib_connection_timeout": ib_connection_timeout,
        "ib_connection_retry_attempts": ib_connection_retry_attempts,
        "ib_connection_retry_delay": ib_connection_retry_delay,
        "ib_historical_timeout_seconds": ib_historical_timeout_seconds,
        "allow_degraded_mode": allow_degraded_mode,
        "passive_config_ttl_seconds": passive_config_ttl_seconds,
    }


@lru_cache()
def _market_data_api_defaults() -> Mapping[str, object]:
    return _resolve_market_data_api_settings(
        _load_market_data_env_defaults(), defaults=_MARKET_DATA_API_BASELINE
    )


@lru_cache()
def _market_data_persistence_defaults() -> Mapping[str, object]:
    return _resolve_market_data_persistence_settings(
        _load_market_data_env_defaults(), defaults=_MARKET_DATA_PERSISTENCE_BASELINE
    )


@lru_cache()
def _market_data_service_defaults() -> Mapping[str, object]:
    merged_defaults = dict(_MARKET_DATA_SERVICE_BASELINE)
    merged_defaults["persistence"] = _market_data_persistence_defaults()
    return _resolve_market_data_service_settings(
        _load_market_data_env_defaults(), defaults=merged_defaults
    )


def load_market_data_example_defaults() -> dict[str, str]:
    """Return default environment values for the Market Data service."""

    return dict(_load_market_data_env_defaults())


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    normalised: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        normalised[key] = value if isinstance(value, str) else str(value)
    return normalised


def _build_market_data_env(env: Mapping[str, object] | None) -> dict[str, str]:
    baseline = load_market_data_example_defaults()
    explicit_env = _normalise_env(env)
    merged: dict[str, str] = dict(baseline)
    merged.update(explicit_env)
    return merged


def _parse_price_normalization_rules(
    raw: str | None, *, default: Mapping[str, float]
) -> Mapping[str, float]:
    if raw is None or not raw.strip():
        return dict(default)

    parsed: dict[str, float] = dict(default)
    pairs = [segment.strip() for segment in raw.split(",") if segment.strip()]
    for pair in pairs:
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        key_token = key.strip()
        if not key_token:
            continue
        try:
            scale = float(value.strip())
        except (TypeError, ValueError):
            continue
        if scale <= 0.0:
            continue
        parsed[key_token] = scale
    return parsed


@dataclass(slots=True, frozen=True)
class MarketDataApiSettings:
    """FastAPI application settings for the Market Data API service."""

    app_name: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["app_name"])
    )
    version: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["version"])
    )
    debug: bool = field(
        default_factory=lambda: bool(_market_data_api_defaults()["debug"])
    )
    docs_url: str | None = field(
        default_factory=lambda: _market_data_api_defaults()["docs_url"]
    )
    redoc_url: str | None = field(
        default_factory=lambda: _market_data_api_defaults()["redoc_url"]
    )
    openapi_url: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["openapi_url"])
    )
    request_id_header: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["request_id_header"])
    )
    default_timeframe: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["default_timeframe"])
    )
    cors_enabled: bool = field(
        default_factory=lambda: bool(_market_data_api_defaults()["cors_enabled"])
    )
    cors_allow_origins: tuple[str, ...] = field(
        default_factory=lambda: tuple(_market_data_api_defaults()["cors_allow_origins"])
    )
    cors_allow_methods: tuple[str, ...] = field(
        default_factory=lambda: tuple(_market_data_api_defaults()["cors_allow_methods"])
    )
    cors_allow_headers: tuple[str, ...] = field(
        default_factory=lambda: tuple(_market_data_api_defaults()["cors_allow_headers"])
    )
    service_registry_enabled: bool = field(
        default_factory=lambda: bool(
            _market_data_api_defaults()["service_registry_enabled"]
        )
    )
    service_registry_name: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["service_registry_name"])
    )
    service_registry_scheme: str = field(
        default_factory=lambda: str(
            _market_data_api_defaults()["service_registry_scheme"]
        )
    )
    service_registry_host: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["service_registry_host"])
    )
    service_registry_port: int = field(
        default_factory=lambda: int(_market_data_api_defaults()["service_registry_port"])
    )
    service_registry_url: str | None = field(
        default_factory=lambda: _market_data_api_defaults()["service_registry_url"]
    )
    service_registry_key: str = field(
        default_factory=lambda: str(_market_data_api_defaults()["service_registry_key"])
    )
    service_registry_heartbeat: float = field(
        default_factory=lambda: float(
            _market_data_api_defaults()["service_registry_heartbeat"]
        )
    )
    service_registry_registration_attempts: int = field(
        default_factory=lambda: int(
            _market_data_api_defaults()["service_registry_registration_attempts"]
        )
    )
    service_registry_restart_mode: str | None = field(
        default_factory=lambda: _market_data_api_defaults().get(
            "service_registry_restart_mode"
        )
    )
    service_registry_docker_container: str | None = field(
        default_factory=lambda: _market_data_api_defaults().get(
            "service_registry_docker_container"
        )
    )
    service_registry_docker_host: str | None = field(
        default_factory=lambda: _market_data_api_defaults().get(
            "service_registry_docker_host"
        )
    )
    ib_connection_required: bool = field(
        default_factory=lambda: bool(_market_data_api_defaults()["ib_connection_required"])
    )
    ib_connection_timeout: float = field(
        default_factory=lambda: float(_market_data_api_defaults()["ib_connection_timeout"])
    )
    ib_connection_retry_attempts: int = field(
        default_factory=lambda: int(_market_data_api_defaults()["ib_connection_retry_attempts"])
    )
    ib_connection_retry_delay: float = field(
        default_factory=lambda: float(_market_data_api_defaults()["ib_connection_retry_delay"])
    )
    ib_historical_timeout_seconds: float = field(
        default_factory=lambda: float(
            _market_data_api_defaults()["ib_historical_timeout_seconds"]
        )
    )
    ib_historical_concurrency: int = field(
        default_factory=lambda: int(
            _market_data_api_defaults().get("ib_historical_concurrency", 0)
        )
    )
    allow_degraded_mode: bool = field(
        default_factory=lambda: bool(_market_data_api_defaults()["allow_degraded_mode"])
    )
    ib_healthcheck_interval_seconds: float = field(
        default_factory=lambda: float(
            _market_data_api_defaults().get("ib_healthcheck_interval_seconds", 60.0)
        )
    )
    ib_healthcheck_failure_threshold: int = field(
        default_factory=lambda: int(
            _market_data_api_defaults().get("ib_healthcheck_failure_threshold", 3)
        )
    )
    ib_healthcheck_alert_cooldown_seconds: float = field(
        default_factory=lambda: float(
            _market_data_api_defaults().get(
                "ib_healthcheck_alert_cooldown_seconds", 3600.0
            )
        )
    )
    ib_restart_url: str | None = field(
        default_factory=lambda: _market_data_api_defaults().get("ib_restart_url")
    )
    ib_restart_docker_container: str | None = field(
        default_factory=lambda: _market_data_api_defaults().get(
            "ib_restart_docker_container"
        )
    )
    ib_restart_docker_host: str | None = field(
        default_factory=lambda: _market_data_api_defaults().get(
            "ib_restart_docker_host"
        )
    )
    ib_restart_timeout_seconds: float = field(
        default_factory=lambda: float(
            _market_data_api_defaults().get("ib_restart_timeout_seconds", 10.0)
        )
    )
    ib_restart_post_restart_grace_seconds: float = field(
        default_factory=lambda: float(
            _market_data_api_defaults().get(
                "ib_restart_post_restart_grace_seconds", 20.0
            )
        )
    )


@dataclass(slots=True, frozen=True)
class MarketDataPersistenceSettings:
    """Configuration options controlling Parquet persistence."""

    enabled: bool = field(
        default_factory=lambda: bool(_market_data_persistence_defaults()["enabled"])
    )
    base_path: str = field(
        default_factory=lambda: str(_market_data_persistence_defaults()["base_path"])
    )
    bars_subdirectory: str | None = field(
        default_factory=lambda: _market_data_persistence_defaults()["bars_subdirectory"]
    )
    dom_subdirectory: str = field(
        default_factory=lambda: str(
            _market_data_persistence_defaults()["dom_subdirectory"]
        )
    )
    dom_metrics_subdirectory: str = field(
        default_factory=lambda: str(
            _market_data_persistence_defaults()["dom_metrics_subdirectory"]
        )
    )
    flush_interval_seconds: float = field(
        default_factory=lambda: float(
            _market_data_persistence_defaults()["flush_interval_seconds"]
        )
    )
    max_batch_size: int = field(
        default_factory=lambda: int(_market_data_persistence_defaults()["max_batch_size"])
    )
    max_queue_size: int = field(
        default_factory=lambda: int(_market_data_persistence_defaults()["max_queue_size"])
    )
    bar_partition_columns: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            _market_data_persistence_defaults()["bar_partition_columns"]
        )
    )
    dom_partition_columns: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            _market_data_persistence_defaults()["dom_partition_columns"]
        )
    )
    dom_metrics_partition_columns: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            _market_data_persistence_defaults()["dom_metrics_partition_columns"]
        )
    )
    max_bar_writer_cache_size: int = field(
        default_factory=lambda: int(
            _market_data_persistence_defaults()["max_bar_writer_cache_size"]
        )
    )
    max_dom_writer_cache_size: int = field(
        default_factory=lambda: int(
            _market_data_persistence_defaults()["max_dom_writer_cache_size"]
        )
    )
    max_dom_metrics_writer_cache_size: int = field(
        default_factory=lambda: int(
            _market_data_persistence_defaults()["max_dom_metrics_writer_cache_size"]
        )
    )
    writer_idle_seconds: float = field(
        default_factory=lambda: float(
            _market_data_persistence_defaults()["writer_idle_seconds"]
        )
    )


@dataclass(slots=True, frozen=True)
class MarketDataServiceSettings:
    """Runtime configuration for market data subscriptions."""

    redis_dom_channel: str = field(
        default_factory=lambda: str(_market_data_service_defaults()["redis_dom_channel"])
    )
    redis_ticker_channel: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["redis_ticker_channel"]
        )
    )
    redis_latest_price_channel: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["redis_latest_price_channel"]
        )
    )
    redis_bar_channel: str = field(
        default_factory=lambda: str(_market_data_service_defaults()["redis_bar_channel"])
    )
    redis_channel_prefix: str = field(
        default_factory=lambda: str(_market_data_service_defaults()["redis_channel_prefix"])
    )
    redis_bar_cache_cap: int | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "redis_bar_cache_cap"
        )
    )
    redis_bar_cache_multiplier: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["redis_bar_cache_multiplier"]
        )
    )
    redis_bar_cache_max_records: int | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "redis_bar_cache_max_records"
        )
    )
    redis_dom_snapshot_window: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults()["redis_dom_snapshot_window"]
        )
    )
    redis_dom_metrics_window: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults()["redis_dom_metrics_window"]
        )
    )
    redis_cache_ttl_seconds: int | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "redis_cache_ttl_seconds"
        )
    )
    redis_dom_cache_ttl_seconds: int | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "redis_dom_cache_ttl_seconds"
        )
    )
    redis_dom_metrics_cache_ttl_seconds: int | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "redis_dom_metrics_cache_ttl_seconds"
        )
    )
    default_depth_rows: int = field(
        default_factory=lambda: int(_market_data_service_defaults()["default_depth_rows"])
    )
    max_concurrent_dom_streams: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults()["max_concurrent_dom_streams"]
        )
    )
    dom_throttle_seconds: float = field(
        default_factory=lambda: float(_market_data_service_defaults()["dom_throttle_seconds"])
    )
    price_throttle_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["price_throttle_seconds"]
        )
    )
    bar_throttle_seconds: float = field(
        default_factory=lambda: float(_market_data_service_defaults()["bar_throttle_seconds"])
    )
    auto_restart: bool = field(
        default_factory=lambda: bool(_market_data_service_defaults()["auto_restart"])
    )
    restart_delay_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["restart_delay_seconds"]
        )
    )
    stream_watchdog_interval: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get("stream_watchdog_interval", 5.0)
        )
    )
    stream_watchdog_timeout: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get("stream_watchdog_timeout", 30.0)
        )
    )
    stream_watchdog_restart_threshold: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults().get("stream_watchdog_restart_threshold", 6)
        )
    )
    stream_watchdog_stale_restart_after_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get(
                "stream_watchdog_stale_restart_after_seconds", 600.0
            )
        )
    )
    stream_watchdog_stale_restart_cooldown_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get(
                "stream_watchdog_stale_restart_cooldown_seconds", 1800.0
            )
        )
    )
    stream_watchdog_stale_restart_disabled_symbols: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            str(symbol).strip().upper()
            for symbol in _market_data_service_defaults().get(
                "stream_watchdog_stale_restart_disabled_symbols", ("IBKR",)
            )
            if str(symbol).strip()
        )
    )
    latest_price_max_delay_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get("latest_price_max_delay_seconds", 1.0)
        )
    )
    websocket_owner_ttl_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get("websocket_owner_ttl_seconds", 90.0)
        )
    )
    bootstrap_retry_delay_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get("bootstrap_retry_delay_seconds", 15.0)
        )
    )
    service_self_restart_enabled: bool = field(
        default_factory=lambda: bool(
            _market_data_service_defaults().get("service_self_restart_enabled", True)
        )
    )
    service_self_restart_cooldown_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get("service_self_restart_cooldown_seconds", 21600.0)
        )
    )
    service_self_restart_url: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "service_self_restart_url"
        )
    )
    broker_runner_restart_enabled: bool = field(
        default_factory=lambda: bool(
            _market_data_service_defaults().get("broker_runner_restart_enabled", True)
        )
    )
    broker_runner_restart_cooldown_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults().get(
                "broker_runner_restart_cooldown_seconds", 600.0
            )
        )
    )
    broker_runner_restart_url: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "broker_runner_restart_url"
        )
    )
    default_bar_size: str = field(
        default_factory=lambda: str(_market_data_service_defaults()["default_bar_size"])
    )
    default_bar_duration: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_bar_duration"]
        )
    )
    default_bar_what_to_show: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_bar_what_to_show"]
        )
    )
    default_bar_use_rth: bool = field(
        default_factory=lambda: bool(_market_data_service_defaults()["default_bar_use_rth"])
    )
    default_stock_exchange: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_stock_exchange"]
        )
    )
    default_stock_currency: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_stock_currency"]
        )
    )
    default_forex_exchange: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_forex_exchange"]
        )
    )
    default_forex_currency: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_forex_currency"]
        )
    )
    default_future_exchange: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_future_exchange"]
        )
    )
    default_future_currency: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_future_currency"]
        )
    )
    default_index_exchange: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_index_exchange"]
        )
    )
    default_index_currency: str = field(
        default_factory=lambda: str(
            _market_data_service_defaults()["default_index_currency"]
        )
    )
    price_normalization_rules: Mapping[str, float] = field(
        default_factory=lambda: dict(
            _market_data_service_defaults()["price_normalization_rules"]
        )
    )
    persistence: MarketDataPersistenceSettings = field(
        default_factory=lambda: MarketDataPersistenceSettings(
            **_market_data_service_defaults()["persistence"]
        )
    )
    max_in_memory_bars: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults().get("max_in_memory_bars", 0)
        )
    )
    service_registry_restart_mode: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "service_registry_restart_mode"
        )
    )
    service_registry_docker_container: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "service_registry_docker_container"
        )
    )
    service_registry_docker_host: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "service_registry_docker_host"
        )
    )
    ib_connection_required: bool = field(
        default_factory=lambda: bool(_market_data_service_defaults()["ib_connection_required"])
    )
    ib_connection_timeout: float = field(
        default_factory=lambda: float(_market_data_service_defaults()["ib_connection_timeout"])
    )
    ib_connection_retry_attempts: int = field(
        default_factory=lambda: int(_market_data_service_defaults()["ib_connection_retry_attempts"])
    )
    ib_connection_retry_delay: float = field(
        default_factory=lambda: float(_market_data_service_defaults()["ib_connection_retry_delay"])
    )
    ib_historical_timeout_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["ib_historical_timeout_seconds"]
        )
    )
    ib_historical_concurrency: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults().get("ib_historical_concurrency", 0)
        )
    )
    allow_degraded_mode: bool = field(
        default_factory=lambda: bool(_market_data_service_defaults()["allow_degraded_mode"])
    )
    ib_healthcheck_interval_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["ib_healthcheck_interval_seconds"]
        )
    )
    ib_healthcheck_failure_threshold: int = field(
        default_factory=lambda: int(
            _market_data_service_defaults()["ib_healthcheck_failure_threshold"]
        )
    )
    ib_healthcheck_alert_cooldown_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["ib_healthcheck_alert_cooldown_seconds"]
        )
    )
    ib_restart_url: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get("ib_restart_url")
    )
    ib_restart_docker_container: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "ib_restart_docker_container"
        )
    )
    ib_restart_docker_host: str | None = field(
        default_factory=lambda: _market_data_service_defaults().get(
            "ib_restart_docker_host"
        )
    )
    ib_restart_timeout_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["ib_restart_timeout_seconds"]
        )
    )
    ib_restart_post_restart_grace_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()[
                "ib_restart_post_restart_grace_seconds"
            ]
        )
    )
    passive_config_ttl_seconds: float = field(
        default_factory=lambda: float(
            _market_data_service_defaults()["passive_config_ttl_seconds"]
        )
    )

    def channel_name(self, base: str) -> str:
        base_token = (base or "").strip()
        prefix = (self.redis_channel_prefix or "").strip()
        if not prefix:
            return base_token
        return f"{prefix}{base_token}"


@dataclass(slots=True)
class MarketDataSubscription:
    """Describe a desired market data subscription."""

    symbol: str
    sec_type: str = "STK"
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    contract: Any | None = None
    enable_dom: bool = True
    enable_ticker: bool = True
    enable_latest_price: bool = False
    enable_bars: bool = False
    depth_rows: int | None = None
    dom_channel: str | None = None
    ticker_channel: str | None = None
    latest_price_channel: str | None = None
    bar_channel: str | None = None
    bar_timeframe: str | None = None
    dom_throttle_seconds: float | None = None
    ticker_throttle_seconds: float | None = None
    bar_throttle_seconds: float | None = None
    ticker_snapshot: bool = False
    bar_size: str | None = None
    bar_duration: str | None = None
    bar_what_to_show: str | None = None
    bar_use_rth: bool | None = None
    keep_up_to_date: bool = True
    metadata: Mapping[str, Any] | None = None
    auto_restart: bool | None = None
    restart_delay_seconds: float | None = None

    def __post_init__(self) -> None:
        self.symbol = self.symbol.strip()
        if not self.symbol:
            raise ValueError("symbol must not be empty")
        self.sec_type = (self.sec_type or "STK").upper()
        if self.exchange:
            self.exchange = self.exchange.upper()
        if self.currency:
            self.currency = self.currency.upper()
        metadata = self.metadata if isinstance(self.metadata, Mapping) else {}
        timeframe_hint = self.bar_timeframe
        if not timeframe_hint:
            raw_metadata_timeframe = metadata.get("bar_timeframe") or metadata.get("timeframe")
            if isinstance(raw_metadata_timeframe, str) and raw_metadata_timeframe.strip():
                timeframe_hint = raw_metadata_timeframe
        if not timeframe_hint:
            timeframe_hint = _resolve_metadata_bar_timeframe(metadata)
        if self.enable_bars and not timeframe_hint:
            raise ValueError("bar_timeframe must be provided when enable_bars=True")
        if timeframe_hint:
            normalized_timeframe = _coerce_supported_bar_timeframe(timeframe_hint)
            if not normalized_timeframe:
                raise ValueError(f"Unsupported bar timeframe: {timeframe_hint}")
            self.bar_timeframe = normalized_timeframe

    @property
    def subscription_id(self) -> str:
        base = self.symbol.upper()
        if self.enable_bars and self.bar_timeframe:
            try:
                timeframe = _normalise_bar_timeframe(self.bar_timeframe)
            except Exception:
                timeframe = None
            if timeframe:
                return f"{base}|{timeframe}"
        return base

    def _channel_name(
        self, settings: MarketDataServiceSettings, base: str | None
    ) -> str:
        base_token = (base or "").strip()
        resolved = settings.channel_name(base_token or "")
        channel = resolved.strip()
        subscription_suffix = (self.symbol or self.subscription_id).strip().upper()
        if not subscription_suffix:
            return channel
        suffix_token = f"-{subscription_suffix}"
        if not channel:
            return subscription_suffix
        if channel.upper().endswith(suffix_token.upper()):
            return channel
        return f"{channel}{suffix_token}"

    def dom_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.dom_channel or settings.redis_dom_channel
        return self._channel_name(settings, base)

    def ticker_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.ticker_channel or settings.redis_ticker_channel
        return self._channel_name(settings, base)

    def latest_price_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.latest_price_channel or settings.redis_latest_price_channel
        return self._channel_name(settings, base)

    def bar_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.bar_channel or settings.redis_bar_channel
        base_token = (base or "").strip()
        resolved_base = settings.channel_name(base_token or "").strip()
        if not resolved_base:
            resolved_base = base_token
        resolved_base = resolved_base.rstrip(".")

        symbol = (self.symbol or "").strip().upper()
        if not symbol:
            subscription = (self.subscription_id or "").strip()
            if "|" in subscription:
                subscription = subscription.split("|", 1)[0]
            symbol = subscription.strip().upper()

        timeframe = self.resolved_bar_timeframe(settings)
        interval_token = _bar_channel_interval_token(timeframe)

        if symbol:
            suffix = f"-{symbol}".upper()
            if resolved_base.upper().endswith(suffix):
                resolved_base = resolved_base[: -len(suffix)]
                resolved_base = resolved_base.rstrip("-")
            suffix = f"-{symbol}-{interval_token}"
            if resolved_base.upper().endswith(suffix.upper()):
                return resolved_base
            return f"{resolved_base}{suffix}"
        if resolved_base.endswith("-*") or resolved_base.endswith("-"):
            return f"{resolved_base}{interval_token}"
        return f"{resolved_base}-*-{interval_token}"

    def dom_throttle(self, settings: MarketDataServiceSettings) -> float:
        return self.dom_throttle_seconds if self.dom_throttle_seconds is not None else settings.dom_throttle_seconds

    def price_throttle(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.ticker_throttle_seconds
            if self.ticker_throttle_seconds is not None
            else settings.price_throttle_seconds
        )

    def bar_throttle(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.bar_throttle_seconds
            if self.bar_throttle_seconds is not None
            else settings.bar_throttle_seconds
        )

    def restart_delay(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.restart_delay_seconds
            if self.restart_delay_seconds is not None
            else settings.restart_delay_seconds
        )

    def should_auto_restart(self, settings: MarketDataServiceSettings) -> bool:
        return self.auto_restart if self.auto_restart is not None else settings.auto_restart

    def resolved_bar_size(self, settings: MarketDataServiceSettings) -> str:
        timeframe_hint: str | None = self.bar_timeframe
        if not timeframe_hint:
            metadata = self.metadata or {}
            raw_metadata_timeframe = metadata.get("bar_timeframe") or metadata.get("timeframe")
            if isinstance(raw_metadata_timeframe, str):
                timeframe_hint = raw_metadata_timeframe

        if timeframe_hint:
            try:
                normalized = _normalise_bar_timeframe(timeframe_hint)
            except ValueError:
                normalized = None
            if normalized:
                try:
                    return _bar_size_from_timeframe(normalized)
                except ValueError:
                    pass

        if self.bar_size:
            return self.bar_size

        return settings.default_bar_size

    def resolved_bar_duration(self, settings: MarketDataServiceSettings) -> str:
        raw_duration = self.bar_duration or settings.default_bar_duration
        timeframe_hint: str | None = self.bar_timeframe
        if not timeframe_hint:
            metadata = self.metadata or {}
            raw_metadata_timeframe = metadata.get("bar_timeframe") or metadata.get("timeframe")
            if isinstance(raw_metadata_timeframe, str):
                timeframe_hint = raw_metadata_timeframe
        return (
            _coerce_bar_lookback_duration(raw_duration, timeframe_hint)
            or settings.default_bar_duration
        )

    def resolved_bar_what_to_show(self, settings: MarketDataServiceSettings) -> str:
        # Prefer explicit value if provided
        if isinstance(self.bar_what_to_show, str) and self.bar_what_to_show.strip():
            return self.bar_what_to_show.strip().upper()

        # Use AGGTRADES for crypto instruments when unspecified
        sec_type = (self.sec_type or "").strip().upper()
        if sec_type == "CRYPTO":
            return "AGGTRADES"
        if sec_type in {"CASH", "FX"}:
            return "MIDPOINT"

        # Fallback to global default
        return settings.default_bar_what_to_show

    def resolved_bar_use_rth(self, settings: MarketDataServiceSettings) -> bool:
        if self.bar_use_rth is not None:
            return self.bar_use_rth
        sec_type = (self.sec_type or "").strip().upper()
        if sec_type in {"FUT", "FUTURE"}:
            return False
        return settings.default_bar_use_rth

    def resolved_bar_timeframe(self, settings: MarketDataServiceSettings) -> str:
        timeframe = self.bar_timeframe
        if timeframe:
            normalised = _coerce_supported_bar_timeframe(timeframe)
            if normalised:
                return normalised
        metadata = self.metadata or {}
        metadata_timeframe = metadata.get("bar_timeframe") or metadata.get("timeframe")
        if isinstance(metadata_timeframe, str):
            try:
                normalized = _coerce_supported_bar_timeframe(metadata_timeframe)
                if normalized:
                    return normalized
            except ValueError:
                pass
        nested_timeframe = _resolve_metadata_bar_timeframe(metadata)
        if nested_timeframe:
            return nested_timeframe
        if self.enable_bars:
            raise ValueError("bar_timeframe must be explicit for bar subscriptions")
        return "bar_1m"


_TIMEFRAME_ALIAS_PATTERN = re.compile(r"^\s*(?:bar_)?(?P<value>\d+)\s*(?P<unit>[a-zA-Z]+)\s*$")
_NORMALISED_TIMEFRAME_PATTERN = re.compile(r"^bar_(?P<value>\d+)(?P<unit>s|m|h|d|w|mo|y)$", re.IGNORECASE)
_BAR_LOOKBACK_PATTERN = re.compile(r"^\s*(?P<value>\d+)\s*bars?\s*$", re.IGNORECASE)
_DURATION_LOOKBACK_PATTERN = re.compile(
    r"^\s*(?P<value>\d+)\s*(?P<unit>[a-zA-Z]+)\s*$"
)


def _coerce_supported_bar_timeframe(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return _normalise_bar_timeframe(value)
    except ValueError:
        return None


def _resolve_metadata_bar_timeframe(metadata: Mapping[str, Any] | None) -> str | None:
    if not isinstance(metadata, Mapping):
        return None
    candidates: list[str] = []
    for stream_key in ("bars", "bar"):
        block = metadata.get(stream_key)
        if not isinstance(block, Mapping):
            continue
        for key in ("bar_timeframe", "timeframe", "barTimeframe"):
            value = block.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value)
        subscribers = block.get("subscribers")
        if isinstance(subscribers, Iterable) and not isinstance(
            subscribers, (str, bytes, bytearray)
        ):
            for subscriber in subscribers:
                if not isinstance(subscriber, Mapping):
                    continue
                for key in ("bar_timeframe", "timeframe", "barTimeframe"):
                    value = subscriber.get(key)
                    if isinstance(value, str) and value.strip():
                        candidates.append(value)
    normalized: set[str] = set()
    for candidate in candidates:
        value = _coerce_supported_bar_timeframe(candidate)
        if value:
            normalized.add(value)
    if len(normalized) == 1:
        return next(iter(normalized))
    return None


def _bar_channel_interval_token(timeframe: str | None) -> str:
    if not timeframe:
        return "1m"
    token = timeframe.replace("bar_", "")
    if token.endswith("mo") and token[:-2].isdigit():
        return f"{token[:-2]}M"
    return token


def _bar_size_from_timeframe(timeframe: str) -> str:
    """Map a normalised timeframe token (``bar_5m``) to an IB bar size string."""

    match = _NORMALISED_TIMEFRAME_PATTERN.match(timeframe)
    if not match:
        raise ValueError(f"Unsupported timeframe token: {timeframe}")

    magnitude = int(match.group("value"))
    unit = match.group("unit").lower()

    suffix_map = {
        "s": ("sec", "secs"),
        "m": ("min", "mins"),
        "h": ("hour", "hours"),
        "d": ("day", "days"),
        "w": ("week", "weeks"),
        "mo": ("month", "months"),
        "y": ("year", "years"),
    }

    suffix_tuple = suffix_map.get(unit)
    if suffix_tuple is None:
        raise ValueError(f"Unsupported timeframe unit: {unit}")

    singular, plural = suffix_tuple
    if unit == "s":
        suffix = plural
    else:
        suffix = singular if magnitude == 1 else plural
    return f"{magnitude} {suffix}"


def _timeframe_seconds(timeframe: str) -> int:
    match = _NORMALISED_TIMEFRAME_PATTERN.match(timeframe)
    if not match:
        raise ValueError(f"Unsupported timeframe token: {timeframe}")
    magnitude = int(match.group("value"))
    unit = match.group("unit").lower()
    factor = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "mo": 30 * 86400,
        "y": 365 * 86400,
    }.get(unit)
    if factor is None:
        raise ValueError(f"Unsupported timeframe unit: {unit}")
    return magnitude * factor


def _coerce_bar_lookback_duration(raw: str | None, timeframe: str | None) -> str | None:
    if not isinstance(raw, str):
        return raw
    match = _BAR_LOOKBACK_PATTERN.match(raw)
    if not match:
        duration_match = _DURATION_LOOKBACK_PATTERN.match(raw)
        if not duration_match:
            return raw
        value = max(1, int(duration_match.group("value")))
        raw_unit = duration_match.group("unit")
        # Normalize compact Strategy Spec values (for example ``10d``) to
        # the shared broker wire contract before strict adapters receive it.
        if raw_unit == "M":
            return f"{value} M"
        unit = raw_unit.lower()
        if unit in {"s", "sec", "secs", "second", "seconds"}:
            return f"{value} S"
        if unit in {"m", "min", "mins", "minute", "minutes"}:
            return f"{value * 60} S"
        if unit in {"h", "hr", "hrs", "hour", "hours"}:
            return f"{value * 3600} S"
        if unit in {"d", "day", "days", "session", "sessions"}:
            return f"{value} D"
        if unit in {"w", "week", "weeks"}:
            return f"{value} W"
        if unit in {"mo", "month", "months"}:
            return f"{value} M"
        if unit in {"y", "yr", "yrs", "year", "years"}:
            return f"{value} Y"
        return raw
    if not timeframe:
        return raw
    try:
        normalized_timeframe = _normalise_bar_timeframe(timeframe)
        interval_seconds = _timeframe_seconds(normalized_timeframe)
    except ValueError:
        return raw
    lookback_bars = max(1, int(match.group("value")))
    total_seconds = max(1, lookback_bars * interval_seconds)
    total_days = math.ceil(total_seconds / 86400)
    if total_days <= 365:
        return f"{total_days} D"
    total_weeks = math.ceil(total_days / 7)
    if total_weeks <= 104:
        return f"{total_weeks} W"
    total_months = math.ceil(total_days / 30)
    if total_months <= 120:
        return f"{total_months} M"
    total_years = math.ceil(total_days / 365)
    return f"{max(1, total_years)} Y"


def _normalise_bar_timeframe(value: str | None) -> str:
    if value is None:
        raise ValueError("timeframe must be provided")
    value = value.strip()
    if not value:
        raise ValueError("timeframe must be a non-empty string")
    if value.lower().startswith("bar_"):
        value = value[4:].strip()

    match = _TIMEFRAME_ALIAS_PATTERN.match(value)
    if not match:
        raise ValueError(f"Unsupported timeframe format: {value}")

    unit_token = match.group("unit")
    if unit_token == "M":
        unit = "mo"
    else:
        unit_alias = unit_token.lower()
        unit_map = {
            "s": "s",
            "sec": "s",
            "secs": "s",
            "second": "s",
            "seconds": "s",
            "m": "m",
            "min": "m",
            "mins": "m",
            "minute": "m",
            "minutes": "m",
            "h": "h",
            "hr": "h",
            "hrs": "h",
            "hour": "h",
            "hours": "h",
            "d": "d",
            "day": "d",
            "days": "d",
            "w": "w",
            "week": "w",
            "weeks": "w",
            "mo": "mo",
            "mon": "mo",
            "month": "mo",
            "months": "mo",
            "y": "y",
            "yr": "y",
            "year": "y",
            "years": "y",
        }
        unit = unit_map.get(unit_alias)
        if unit is None:
            raise ValueError(f"Unsupported timeframe unit: {unit_alias}")

    numeric = match.group("value")
    return f"bar_{numeric}{unit}"


def load_market_data_settings(env: Mapping[str, str] | None = None) -> MarketDataServiceSettings:
    """Load :class:`MarketDataServiceSettings` from environment variables."""

    env_map = _build_market_data_env(env)
    defaults = _market_data_service_defaults()
    resolved = _resolve_market_data_service_settings(env_map, defaults=defaults)
    persistence_settings = MarketDataPersistenceSettings(
        **resolved["persistence"]
    )
    resolved["persistence"] = persistence_settings
    return MarketDataServiceSettings(**resolved)


def load_market_data_api_settings(
    env: Mapping[str, str] | None = None,
) -> MarketDataApiSettings:
    """Load :class:`MarketDataApiSettings` from environment variables."""

    env_map = _build_market_data_env(env)
    defaults = _market_data_api_defaults()
    resolved = _resolve_market_data_api_settings(env_map, defaults=defaults)
    return MarketDataApiSettings(**resolved)
