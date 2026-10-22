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
