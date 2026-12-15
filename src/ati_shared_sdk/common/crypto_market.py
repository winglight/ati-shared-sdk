"""Business symbol aliases for new crypto market selections."""

_BTC_QUOTE_ALIASES = {
    "BTCUSD": "BTC-USDC",
    "BTC-USD": "BTC-USDC",
    "BTCUSDC": "BTC-USDC",
    "BTC-USDT": "BTC-USDT",
    "BTCUSDT": "BTC-USDT",
}


def normalize_crypto_market_selection(symbol: str) -> str:
    """Normalize a user's crypto pair without changing provider instrument IDs."""
    token = symbol.strip().upper().replace("/", "-").replace("_", "-")
    return _BTC_QUOTE_ALIASES.get(token, token)
