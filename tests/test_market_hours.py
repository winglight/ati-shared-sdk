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


def test_us_equity_extended_hours_cover_pre_and_post_market() -> None:
    # 13:00 ET is outside regular hours but inside IBKR's default ETH window.
    afternoon = datetime(2026, 8, 17, 21, 0, tzinfo=timezone.utc)
    assert not is_market_open(afternoon, symbol="SPY")
    assert is_market_open(afternoon, symbol="SPY", extended_hours=True)

    next_day = next_market_open(
        datetime(2026, 8, 17, 22, 0, tzinfo=timezone.utc),
        symbol="SPY",
        extended_hours=True,
    )
    assert next_day.hour == 4
