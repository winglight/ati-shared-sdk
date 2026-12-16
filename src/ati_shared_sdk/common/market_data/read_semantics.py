"""Shared epoch for source interpretation in prepared historical bar payloads."""

# Separate from immutable on-disk source identity. Bump whenever metadata
# interpretation changes, even when the physical Parquet files do not.
BAR_READ_SEMANTICS_VERSION = "market-bars-read.v2"

# Reserved producer evidence, derived independently for each physical file.
# Contract identity includes the recorded expiry because vendors reuse short
# raw symbols. No value is inferred for unknown providers or missing schedules.
# This optional, independently versioned projection does not change the v2
# clock contract. Requested fields already participate in query/cache identity.
BAR_REGIME_SOURCE_FIELDS = (
    "sourceContract", "sourceContinuousContractMethod", "sourcePriceAdjustment",
    "sourceRegimeSemantics",
)
BAR_REGIME_PROJECTION_VERSION = "market-bars-regime-projection.v1"
DATABENTO_CONTRACT_SEGMENT_SEMANTICS = "databento_expiration_contract_segments.v1"

# A payload can carry a current epoch yet deliberately project away a source
# clock. Current historical consumers require evidence these fields were read,
# including fields absent in the source, rather than inferring from columns.
BAR_TIMING_FIELDS = (
    "end", "availableAt", "available_at", "is_closed", "isClosed", "closed",
    "availableAtSource", "availabilityDerivation", "aggregationBoundary",
    "barTimeSemantics", "sourceDailyPolicy",
)

# Opt-in producer provenance for native-context coverage. This does not alter
# existing clock interpretation or require older ordinary replay locators to
# contain context evidence. Projection and the context evaluator version enter
# query/evidence identity independently.
BAR_CONTEXT_SOURCE_FIELDS = ("sourceContextSemantics",)
MNQ_HOURLY_SOURCE_SEMANTICS = "databento_glbx_ohlcv_1h.utc_hour.v1"
MNQ_DAILY_SOURCE_SEMANTICS = "databento_glbx_ohlcv_1m.chicago_group.v1"

# Optional archived intraday projection. The requested field gives new pages a
# distinct identity while existing v2 references keep their original meaning.
DATABENTO_INTRADAY_CLOCK_FIELD = "databentoIntradayClock"
DATABENTO_INTRADAY_CLOCK_VERSION = "databento_glbx_ohlcv_1m.utc_floor.v1"
DATABENTO_INTRADAY_CLOCK_TIMEFRAMES = frozenset({"5m", "15m"})
BAR_REVISION_FIELDS = ("revisionAvailableAt", "revision_available_at")

# Physical Databento trade-only minute archives and their five-minute aggregates.
DATABENTO_TRADE_BARS_FIELD = "databentoTradeBars"
DATABENTO_TRADE_BARS_VERSION = "databento_glbx_ohlcv_1m.trade_only.v1"


# Explicit opt-in. This marker is a physical producer field, never derived from
# request configuration. Its presence in fields separates prepared query caches.
MICROSTRUCTURE_PROJECTION_VERSION = "microstructure-minute-v1"


def microstructure_projection(adapter):
    if adapter is None:
        return ()
    from ati_shared_sdk.common.microstructure_features import MicrostructureAdapter, required_source_fields
    checked = MicrostructureAdapter.model_validate(adapter)
    return required_source_fields(checked.feature_ids, include_target=True)


def validate_microstructure_raw(row, *, fields, symbol=None, timeframe=None):
    """Check source evidence before historical readers normalize timestamps."""
    if "sourceContractRef" not in fields:
        return
    import math
    import re
    from datetime import datetime, timedelta
    from ati_shared_sdk.common.microstructure_features import QUOTE_FIELDS, CARRIER_FIELDS, TARGET_FIELDS
    if any(name not in row or row[name] is None for name in fields if name in (
            "timestamp", "end", "symbol", "timeframe", "sourceContractRef",
            "quoteAvailableAt", "tradeAvailableAt", *QUOTE_FIELDS, *CARRIER_FIELDS, *TARGET_FIELDS)):
        raise ValueError("microstructure_source_projection_missing")
    if (row.get("symbol") not in {"SPY", "QQQ"} or row.get("timeframe") != "1m"
            or (symbol is not None and row["symbol"] != symbol)
            or (timeframe is not None and timeframe != "1m")):
        raise ValueError("microstructure_source_identity_mismatch")
    if not re.fullmatch(r"[0-9a-f]{64}", str(row.get("sourceContractRef", ""))):
        raise ValueError("microstructure_source_contract_ref_missing")
    for name in ("timestamp", "end", "quoteAvailableAt", "tradeAvailableAt"):
        if name not in fields:
            continue
        value = row[name]
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("microstructure_explicit_utc_clock_required")
    for name in set(fields) & set((*QUOTE_FIELDS, *CARRIER_FIELDS, *TARGET_FIELDS)):
        value = row[name]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("microstructure_source_numeric_invalid")


# Optional projection only; legacy market-bars-read.v2 identity is unchanged.
DAILY_CLOCK_PROJECTION_VERSION = "daily-clock-projection.v1"
DAILY_CLOCK_FIELDS = ("dailyClockProof", "dailyClockReceipt")

# Opt-in minute-context producer contract; never infer from hourly OHLC.
MNQ_MINUTE_CONTEXT_SOURCE_SEMANTICS = "databento_glbx_ohlcv_1m.utc_15m_complete.eth.v1"
