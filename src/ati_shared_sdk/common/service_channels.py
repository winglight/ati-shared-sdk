"""Shared helpers for resolving Redis channel configuration."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Mapping

from ati_shared_sdk.common.env_shared import load_shared_env_values, parse_env_file

__all__ = [
    "ACCOUNT_CHANNEL_ENV_VARS",
    "SPEC_CHANNEL_DEFAULTS",
    "resolve_account_channels",
    "build_market_data_cache_key",
    "build_market_data_topic",
    "resolve_market_data_channels",
    "resolve_orders_channels",
]


ROOT_DIR = Path(__file__).resolve().parents[2]
_ACCOUNT_ENV_PATH = ROOT_DIR / "config" / "account_service.env.example"
_MARKET_DATA_ENV_PATH = ROOT_DIR / "config" / "market_data_service.env.example"
_ORDERS_ENV_PATH = ROOT_DIR / "config" / "orders_service.env.example"


ACCOUNT_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "ACCOUNT_REDIS_CHANNEL_PREFIX",
    "ACCOUNT_REDIS_ACCOUNT_CHANNEL",
    "ACCOUNT_REDIS_POSITIONS_CHANNEL",
    "ACCOUNT_REDIS_POSITION_PRICES_CHANNEL",
)

MARKET_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "MARKET_DATA_REDIS_CHANNEL_PREFIX",
    "MARKET_DATA_REDIS_DOM_CHANNEL",
    "MARKET_DATA_REDIS_TICKER_CHANNEL",
    "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL",
    "MARKET_DATA_REDIS_BAR_CHANNEL",
)

ORDERS_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "ORDERS_REDIS_CHANNEL_PREFIX",
    "ORDERS_REDIS_STATUS_CHANNEL",
    "ORDERS_REDIS_FILL_CHANNEL",
    "ORDERS_REDIS_SYNC_CHANNEL",
)

SPEC_CHANNEL_DEFAULTS: dict[str, str] = {
    "spec_deploy": "studio.spec.deploy",
    "risk_score": "risk.score",
    "exit_signal": "risk.exit",
}


@lru_cache()
def _load_account_example_defaults() -> Mapping[str, str]:
    if _ACCOUNT_ENV_PATH.exists():
        return parse_env_file(_ACCOUNT_ENV_PATH)
    return {
        "ACCOUNT_REDIS_CHANNEL_PREFIX": "",
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL": "account.snapshots",
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": "account.positions",
        "ACCOUNT_REDIS_POSITION_PRICES_CHANNEL": "account.position_pricing",
    }


@lru_cache()
def _load_market_data_example_defaults() -> Mapping[str, str]:
    if _MARKET_DATA_ENV_PATH.exists():
        return parse_env_file(_MARKET_DATA_ENV_PATH)
    return {
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": "",
        "MARKET_DATA_REDIS_DOM_CHANNEL": "market.dom",
        "MARKET_DATA_REDIS_TICKER_CHANNEL": "market.ticker",
        "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL": "market.price.latest",
        "MARKET_DATA_REDIS_BAR_CHANNEL": "market.bar",
    }


@lru_cache()
def _load_orders_example_defaults() -> Mapping[str, str]:
    if _ORDERS_ENV_PATH.exists():
        return parse_env_file(_ORDERS_ENV_PATH)
    return {
        "ORDERS_REDIS_CHANNEL_PREFIX": "",
        "ORDERS_REDIS_STATUS_CHANNEL": "orders.status",
        "ORDERS_REDIS_FILL_CHANNEL": "orders.fill",
        "ORDERS_REDIS_SYNC_CHANNEL": "orders.sync",
    }


def _pick_channel_value(
    env: Mapping[str, str], defaults: Mapping[str, str], key: str
) -> str:
    value = env.get(key)
    if value is None or str(value).strip() == "":
        return str(defaults.get(key, ""))
    return str(value)


def resolve_account_channels(env: Mapping[str, str] | None = None) -> dict[str, str]:
    baseline = _load_account_example_defaults()
    merged_env: dict[str, str] = dict(baseline)
    merged_env.update(os.environ)
    if env:
        merged_env.update(env)

    return {
        "ACCOUNT_REDIS_CHANNEL_PREFIX": _pick_channel_value(
            merged_env, baseline, "ACCOUNT_REDIS_CHANNEL_PREFIX"
        ),
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL": _pick_channel_value(
            merged_env, baseline, "ACCOUNT_REDIS_ACCOUNT_CHANNEL"
        ),
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": _pick_channel_value(
            merged_env, baseline, "ACCOUNT_REDIS_POSITIONS_CHANNEL"
        ),
        "ACCOUNT_REDIS_POSITION_PRICES_CHANNEL": _pick_channel_value(
            merged_env, baseline, "ACCOUNT_REDIS_POSITION_PRICES_CHANNEL"
        ),
    }


def resolve_market_data_channels(env: Mapping[str, str] | None = None) -> dict[str, str]:
    baseline = _load_market_data_example_defaults()
    merged_env: dict[str, str] = dict(baseline)
    merged_env.update(os.environ)
    if env:
        merged_env.update(env)

    shared_overrides = load_shared_env_values(MARKET_CHANNEL_ENV_VARS, prefer_env=False)
    for key, value in shared_overrides.items():
        if value:
            merged_env[key] = value

    return {
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": _pick_channel_value(
            merged_env, baseline, "MARKET_DATA_REDIS_CHANNEL_PREFIX"
        ),
        "MARKET_DATA_REDIS_DOM_CHANNEL": _pick_channel_value(
            merged_env, baseline, "MARKET_DATA_REDIS_DOM_CHANNEL"
        ),
        "MARKET_DATA_REDIS_TICKER_CHANNEL": _pick_channel_value(
            merged_env, baseline, "MARKET_DATA_REDIS_TICKER_CHANNEL"
        ),
        "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL": _pick_channel_value(
            merged_env, baseline, "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL"
        ),
        "MARKET_DATA_REDIS_BAR_CHANNEL": _pick_channel_value(
            merged_env, baseline, "MARKET_DATA_REDIS_BAR_CHANNEL"
        ),
    }


def resolve_orders_channels(env: Mapping[str, str] | None = None) -> dict[str, str]:
    baseline = _load_orders_example_defaults()
    merged_env: dict[str, str] = dict(baseline)
    merged_env.update(os.environ)
    if env:
        merged_env.update(env)

    return {
        "ORDERS_REDIS_CHANNEL_PREFIX": _pick_channel_value(
            merged_env, baseline, "ORDERS_REDIS_CHANNEL_PREFIX"
        ),
        "ORDERS_REDIS_STATUS_CHANNEL": _pick_channel_value(
            merged_env, baseline, "ORDERS_REDIS_STATUS_CHANNEL"
        ),
        "ORDERS_REDIS_FILL_CHANNEL": _pick_channel_value(
            merged_env, baseline, "ORDERS_REDIS_FILL_CHANNEL"
        ),
        "ORDERS_REDIS_SYNC_CHANNEL": _pick_channel_value(
            merged_env, baseline, "ORDERS_REDIS_SYNC_CHANNEL"
        ),
    }


def build_market_data_topic(
    stream: str,
    symbol: str,
    *,
    timeframe: str | None = None,
    prefix: str = "md",
) -> str:
    normalized_stream = str(stream or "").strip().lower()
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_prefix = str(prefix or "").strip().lower() or "md"
    stream_token = "bar" if normalized_stream == "bars" else normalized_stream
    if stream_token == "bar":
        timeframe_token = str(timeframe or "").strip().lower()
        if not timeframe_token:
            raise ValueError("bars topic requires timeframe")
        return f"{normalized_prefix}.{stream_token}.{normalized_symbol}.{timeframe_token}"
    return f"{normalized_prefix}.{stream_token}.{normalized_symbol}"


def build_market_data_cache_key(
    stream: str,
    symbol: str,
    *,
    timeframe: str | None = None,
    prefix: str = "md",
) -> str:
    normalized_stream = str(stream or "").strip().lower()
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_prefix = str(prefix or "").strip().lower() or "md"
    if normalized_stream == "bars":
        timeframe_token = str(timeframe or "").strip().lower()
        if not timeframe_token:
            raise ValueError("bars cache key requires timeframe")
        return f"{normalized_prefix}:bars:{normalized_symbol}:{timeframe_token}"
    return f"{normalized_prefix}:{normalized_stream}:{normalized_symbol}"
