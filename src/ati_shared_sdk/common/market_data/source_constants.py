"""Existing source protocol constants, shared without service imports."""
from typing import Literal


SampleTimeframe = Literal["5m", "1d", "4h"]

DATABENTO_DAILY_POLICY = (
    "Aggregate each raw contract on CME Chicago trade date (17:00 session start), "
    "select whole bar by expiry UTC-date interval"
)

DAILY_AVAILABILITY_DERIVATION = "databento_cme_trade_date_aggregation_boundary.v1"

MAX_ROWS = 500

MAX_PAGES = 8

MAX_BYTES = 512 * 1024

CURSOR_TTL = 300

SAMPLE_FIELDS = [
    "symbol", "timestamp", "open", "high", "low", "close", "volume",
    "stored_timestamp", "stored_timestamp_type", "stored_timestamp_timezone", "timestamp_normalization",
    "start_timestamp", "end_timestamp", "available_at", "is_closed",
]
