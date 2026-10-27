"""Pure canonical asset-class vocabulary shared by execution and brokers."""
from typing import Any

_ASSET_ALIASES = {
    "STOCK": "STK",
    "EQUITY": "STK",
    "US_EQUITY": "STK",
    "FUTURE": "FUT",
    "FUTURES": "FUT",
    "OPTION": "OPT",
    "OPTIONS": "OPT",
    "IOPT": "OPT",
    # Legacy symbol inference emits CRYPTO for USD/USDT spot pairs. The
    # manifest vocabulary is explicit about spot versus perpetual products.
    "CRYPTO": "CRYPTO_SPOT",
}


def normalize_asset_class(value: Any) -> str:
    token = str(value or "").strip().upper()
    return _ASSET_ALIASES.get(token, token)


