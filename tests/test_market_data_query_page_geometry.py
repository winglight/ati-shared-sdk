"""Default transport geometry changes no requested history or explicit limits."""
from datetime import UTC, datetime, timedelta
import math
import pytest

from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient
from ati_shared_sdk.common.market_data.read_semantics import BAR_REVISION_FIELDS, DATABENTO_INTRADAY_CLOCK_FIELD
from ati_shared_sdk.common.market_data.references import _MGET_BATCH_SIZE, _TIMESTAMP_BATCH_SIZE


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_limit",[None,10000,17])
async def test_default_pages_align_with_reader_batch_and_preserve_all_source_rows(explicit_limit):
    client=StudioMarketDataQueryClient(service_secret="fixture",
        **({"max_rows":explicit_limit} if explicit_limit is not None else {}))
    start=datetime(2022,1,1,tzinfo=UTC)
    total=5040
    position=0
    create=None
    async def request(method,path,**kwargs):
        nonlocal position,create
        if path=="/internal/query/sessions":
            create=kwargs["json"]
            return {"sessionId":"fixture","cursor":"0"}
        if path.endswith("/chunks/next"):
            assert kwargs["json"]["cursor"]==str(position)
            count=min(create["maxRows"],total-position)
            position+=count
            return {"datasetKey":"SPY|1m","redisKey":f"key-{position}","checksum":str(position),
                "chunkId":str(position),"rowCount":count,"done":position==total,
                "nextCursor":None if position==total else str(position)}
        return {}
    client._request=request
    result=await client.prepare_references([("SPY","1m")],start=start,
        end=start+timedelta(days=31),require_complete_coverage=False)
    maximum=explicit_limit if explicit_limit is not None else _TIMESTAMP_BATCH_SIZE//_MGET_BATCH_SIZE
    if explicit_limit is None:
        assert maximum==2048
    assert create["maxRows"]==maximum and create["maxBytes"]==8*1024*1024
    assert create["startTime"]==start.isoformat()
    assert create["endTime"]==(start+timedelta(days=31)).isoformat()
    assert result["datasetRowCounts"]["SPY|1m"]==total
    assert len(result["references"])==math.ceil(total/maximum)
    assert position==total


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe,projected", [("1m", False), ("5m", True), ("15m", True), ("1d", False)])
async def test_reference_request_opts_into_archived_intraday_clock(timeframe, projected):
    client = StudioMarketDataQueryClient(service_secret="fixture")
    fields = []

    async def request(method, path, **kwargs):
        fields.extend(kwargs["json"]["fields"])
        return {"sessionId": "fixture"}

    client._request = request
    start = datetime(2025, 4, 1, tzinfo=UTC)
    await client._open_reference_session(
        [("MNQ", timeframe)], start=start, end=start + timedelta(days=30),
        adjustment_view="qfq_split", require_complete_coverage=False,
    )
    assert (DATABENTO_INTRADAY_CLOCK_FIELD in fields) is projected
    assert set(fields).intersection(BAR_REVISION_FIELDS) == (set(BAR_REVISION_FIELDS) if projected else set())

