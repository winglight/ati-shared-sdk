from datetime import UTC, datetime, timedelta
import hashlib
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pyarrow as pa
import pytest

from ati_shared_sdk.common.market_data import mnq_pause as pause
from ati_shared_sdk.common.market_data.source_constants import DAILY_AVAILABILITY_DERIVATION, DATABENTO_DAILY_POLICY
from ati_shared_sdk.common.rust_historical import _mnq_daily_boundary

STAMP = datetime(2020, 3, 30, 20, 25, tzinfo=UTC)


def sample(monkeypatch, stamp=STAMP):
    values = (10., 11., 9., 10., 50.)
    monkeypatch.setitem(pause._LABELS, stamp, hashlib.sha256(struct.pack(">5d", *values)).hexdigest())
    rows = [dict(timestamp=stamp + timedelta(minutes=i), symbol="MNQ", open=10., high=11.,
                 low=9., close=10., volume=50.) for i in (-15, 0, 5)]
    table = pa.Table.from_pylist(rows).replace_schema_metadata({b"ati.read_semantics": b"test"})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    data = sink.getvalue().to_pybytes()
    chunk = dict(datasetKey="MNQ|5m", rowCount=3, checksum=hashlib.sha256(data).hexdigest(), redisKey="raw",
                 metadata=dict(chunkStartTime=rows[0]["timestamp"].isoformat(),
                               chunkEndTime=rows[-1]["timestamp"].isoformat(),
                               sourceIdentityPinned=True, adjustmentView="raw",
                               instrumentId="future.MNQ", calendar="CME_FUTURES"))
    return rows, data, chunk


@pytest.mark.asyncio
async def test_projection_keeps_original_and_seals_receipt(monkeypatch):
    rows, data, chunk = sample(monkeypatch)
    redis = SimpleNamespace(set=AsyncMock(return_value=True))
    client = SimpleNamespace(_chunk_payload=AsyncMock(return_value=data),
                             _redis_manager=SimpleNamespace(get_client=AsyncMock(return_value=redis)))
    seen = set()
    ref = await pause.project_reference(client, chunk, seen)
    key, output = redis.set.await_args.args
    assert key == ref["redisKey"] == "cloud:studio-md:query:payload:" + hashlib.sha256(output).hexdigest()
    assert chunk["redisKey"] == "raw" and chunk["rowCount"] == 3 and ref["rowCount"] == 2
    with pa.ipc.open_stream(output) as reader:
        assert reader.schema.metadata[b"ati.read_semantics"] == b"test"
        receipt = json.loads(reader.schema.metadata[b"ati.pause_quarantine"])
        assert receipt == ref["metadata"]["pauseQuarantine"]
        assert receipt["parentChecksum"] == chunk["checksum"]
        assert reader.read_all().to_pylist() == [rows[0], rows[2]]
    assert seen == {STAMP}
    with pytest.raises(ValueError, match="conflict"):
        await pause.project_reference(client, chunk, seen)
    for k, v in (("sourceIdentityPinned",False),("instrumentId","future.NQ"),("adjustmentView","split")):
        other = {**chunk, "metadata": {**chunk["metadata"], k:v}}
        assert await pause.project_reference(client, other, set()) is other
    redis.set.assert_awaited_once()


def test_unreviewed_or_changed_bars_never_removed(monkeypatch):
    _, data, chunk = sample(monkeypatch)
    monkeypatch.setitem(pause._LABELS, STAMP, "different")
    with pytest.raises(ValueError, match="conflict"):
        pause._project(data, chunk, set())
    monkeypatch.delitem(pause._LABELS, STAMP)
    assert pause._project(data, chunk, set()) is None
    _, data, chunk = sample(monkeypatch, STAMP+timedelta(minutes=5))
    with pytest.raises(ValueError, match="conflict"):
        pause._project(data, chunk, set())


@pytest.mark.parametrize("month,hour", [(1,23), (7,22)])
def test_daily_uses_closed_chicago_context_only(month,hour):
    day = datetime(2024,month,16,tzinfo=UTC)
    label = int(day.timestamp())
    boundary = day.replace(hour=hour)
    row = dict(isClosed=True, availabilityDerivation=DAILY_AVAILABILITY_DERIVATION,
               sourceDailyPolicy=DATABENTO_DAILY_POLICY, barTimeSemantics="trade_date_label",
               availableAt=boundary, aggregationBoundary=boundary)
    assert _mnq_daily_boundary(row,label) == int(boundary.timestamp())
    for change in (dict(isClosed=False),dict(availableAt=boundary+timedelta(minutes=1)),
                   dict(sourceDailyPolicy=None),dict(aggregationBoundary=day)):
        with pytest.raises(ValueError,match="UNVERIFIED"):
            _mnq_daily_boundary({**row, **change},label)


def test_maintenance_is_bound_to_the_correct_bar_width(monkeypatch):
    stamp = datetime(2020, 3, 31, 21, tzinfo=UTC)
    assert pause.applies("MNQ|1h",stamp,stamp)
    assert not pause.applies("MNQ|5m",stamp,stamp)
    assert not pause.applies("MNQ|1d",stamp,stamp)
    _, data, chunk = sample(monkeypatch, stamp)
    monkeypatch.setitem(pause._HOURLY, stamp, pause._LABELS[stamp])
    chunk["datasetKey"] = "MNQ|1h"
    assert pause._project(data,chunk,set())[1] == 2
