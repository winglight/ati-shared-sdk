from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.market_data.history_execution import execution_window
from ati_shared_sdk.common.market_data.preparation import (
    HistoricalMarketDataPipeline,
    HistoricalWarmupNeverReady,
)
from ati_shared_sdk.common.market_data.references import encode_reference_locator


PRIMARY = ("MNQ", "5m")
MINUTE = ("MNQ", "1m")
REQUESTED = datetime(2019, 5, 6, tzinfo=UTC)
MONDAY_OPEN = datetime(2019, 5, 6, 13, 30, tzinfo=UTC)
TUESDAY_OPEN = MONDAY_OPEN + timedelta(days=1)
MINUTE_STEP = timedelta(minutes=1)


def cash_rows(opened, count=390):
    return [{"timestamp": opened + i * MINUTE_STEP, "is_closed": True} for i in range(count)]


class Reader:
    def __init__(self, minute_rows, primary_rows):
        self.rows = {PRIMARY: primary_rows, MINUTE: minute_rows}

    async def read_bars(self, locator, *, symbol, timeframe, start, end, first_at_or_after=None, **options):
        rows = [row for row in self.rows[(symbol, timeframe)] if start <= row["timestamp"] <= end]
        if first_at_or_after is not None:
            last = next((i + 1 for i, row in enumerate(rows) if row["timestamp"] >= first_at_or_after), len(rows))
            return rows[:last]
        return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_complete", [True, False])
async def test_poc_uses_a_complete_cash_session_instead_of_a_generic_minute_count(prior_complete):
    source_start = datetime(2019, 5, 5, 22, 3, tzinfo=UTC)
    friday_open = MONDAY_OPEN - timedelta(days=3)
    if prior_complete:
        source_start = friday_open
    minute = (cash_rows(friday_open) if prior_complete else []) + cash_rows(MONDAY_OPEN) + cash_rows(TUESDAY_OPEN, 6)
    primary = [{"timestamp": t} for t in (
        REQUESTED - timedelta(minutes=5), REQUESTED, MONDAY_OPEN,
        TUESDAY_OPEN + timedelta(minutes=5), TUESDAY_OPEN + timedelta(minutes=10),
    )]
    pipeline = HistoricalMarketDataPipeline(query_client=None, cache_reader=Reader(minute, primary))
    pipeline._prepare_references = AsyncMock(return_value={
        "references": [], "sourceCoverageStartTimes": {"MNQ|1m": source_start.isoformat()},
    })
    end = TUESDAY_OPEN + timedelta(minutes=15)
    result = await pipeline._prepare_with_history(
        [PRIMARY, MINUTE], start_times={PRIMARY: primary[0]["timestamp"], MINUTE: friday_open},
        default_start=REQUESTED, end=end, require_complete_coverage=False,
        required_coverage_start=REQUESTED, required_coverage_end=end,
        history_requirements={PRIMARY: HistoryRequirement.bars(1)}, prior_cash_poc_source=MINUTE,
    )
    request = SimpleNamespace(start_time=REQUESTED, end_time=end, market_data_snapshot_locator=encode_reference_locator(result))
    window = execution_window(request)
    expected_start = REQUESTED if prior_complete else TUESDAY_OPEN + timedelta(minutes=5)
    assert window["executionStartTime"] == expected_start.isoformat()
    assert window["requestedStartTime"] == REQUESTED.isoformat()
    assert window["endTime"] == end.isoformat()
    if prior_complete:
        assert window["warmupSkippedInterval"] is None
    else:
        assert window["warmupSkippedInterval"] == {
            "startTime": REQUESTED.isoformat(), "endTime": expected_start.isoformat(), "endExclusive": True,
        }
        assert window["warmupReason"] == "waiting_for_complete_prior_cash_session"


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["missing", "unclosed"])
async def test_poc_cannot_use_an_incomplete_prior_cash_session(defect):
    minute = cash_rows(MONDAY_OPEN)
    if defect == "missing":
        del minute[138]
    else:
        minute[138]["is_closed"] = False
    minute.extend(cash_rows(TUESDAY_OPEN, 10))
    pipeline = HistoricalMarketDataPipeline(
        query_client=None, cache_reader=Reader(minute, [{"timestamp": TUESDAY_OPEN}]),
    )
    pipeline._prepare_references = AsyncMock(return_value={"references": []})
    end = TUESDAY_OPEN + timedelta(minutes=15)
    with pytest.raises(HistoricalWarmupNeverReady, match="prior_cash_poc_warmup_unavailable"):
        await pipeline._prepare_with_history(
            [PRIMARY, MINUTE], start_times={PRIMARY: REQUESTED, MINUTE: REQUESTED},
            default_start=REQUESTED, end=end, require_complete_coverage=False,
            required_coverage_start=REQUESTED, required_coverage_end=end,
            history_requirements={}, prior_cash_poc_source=MINUTE,
        )
