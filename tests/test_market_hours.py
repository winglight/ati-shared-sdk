from __future__ import annotations

from datetime import datetime, timezone

from ati_shared_sdk.common.market_hours import is_market_open, next_market_open


def test_crypto_markets_are_open_24x7_by_security_type() -> None:
    sunday = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)

    for sec_type, symbol in (
        ("CRYPTO", "BTC/USDT"),
        ("CRYPTO_SPOT", "BTC/USDT"),
        ("CRYPTO_PERPETUAL", "BTC/USDT:USDT"),
    ):
        assert is_market_open(
            sunday,
            symbol=symbol,
            exchange="OKX",
            sec_type=sec_type,
        )
        assert next_market_open(
            sunday,
            symbol=symbol,
            exchange="OKX",
            sec_type=sec_type,
        ).astimezone(timezone.utc) == sunday


def test_known_crypto_exchange_is_24x7_when_legacy_payload_omits_type() -> None:
    sunday = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)

    assert is_market_open(
        sunday,
        symbol="BTC/USDT",
        exchange="OKX",
        sec_type=None,
    )
