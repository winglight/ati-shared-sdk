from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from struct import Struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pyarrow as pa
import pytest
from pydantic import BaseModel, Field

from ati_shared_sdk.common.market_data.historical_bar_columns import HistoricalBarColumns
from ati_shared_sdk.common.market_data.read_semantics import BAR_CONTEXT_SOURCE_FIELDS, BAR_READ_SEMANTICS_VERSION, BAR_TIMING_FIELDS
from ati_shared_sdk.common.market_data.references import MarketDataReferenceError, StudioMarketDataReferenceReader, encode_reference_locator
from ati_shared_sdk.common.rust_historical import _encode_columns, _encode_plan, _pack_plan, _read_report, _write_series, run_historical_studio


def columns(*labels: datetime, null_price: bool = False) -> HistoricalBarColumns:
    marks = pa.array(labels, type=pa.timestamp("us", tz="UTC"))
    opening = pa.array([None if null_price else 100.25] * len(labels), type=pa.float64())
    rest = [pa.array([value] * len(labels)) for value in (101.0, 100.0, 100.5, 60)]
    return HistoricalBarColumns(pa.record_batch([marks, opening, *rest],
        names=["timestamp", "open", "high", "low", "close", "volume"]), labels[0], labels[-1])


def test_column_packing_preserves_dst_at_the_bar_close():
    before = datetime(2025, 3, 9, 6, 50, tzinfo=UTC)
    after = before + timedelta(minutes=5)
    length = Struct("<I")
    row = Struct("<qi5dB")
    assert _encode_columns(columns(before, after), 300) == (
        length.pack(2)
        + row.pack(int(before.timestamp()), 6900, 100.25, 101.0, 100.0, 100.5, 60.0, 0)
        + row.pack(int(after.timestamp()), 10800, 100.25, 101.0, 100.0, 100.5, 60.0, 0)
    )


def test_column_packing_rejects_subsecond_and_null_values():
    clock = datetime(2025, 3, 9, 6, 50, tzinfo=UTC)
    with pytest.raises(ValueError, match="RUST_STUDIO_CLOCK_INVALID"):
        _encode_columns(columns(clock + timedelta(microseconds=1)), 300)
    with pytest.raises(ValueError, match="RUST_STUDIO_BAR_INVALID"):
        _encode_columns(columns(clock, null_price=True), 300)


def test_plan_projects_legacy_inclusive_window_without_mutating_frozen_request():
    start = datetime.fromisoformat("2025-12-31T00:00:00.000001-05:00")
    execution_start = datetime.fromisoformat("2025-12-31T09:30:00.000001-05:00")
    end = datetime.fromisoformat("2025-12-31T23:59:59.999999-05:00")
    request = {"workflowId": "frozen", "startTime": start.isoformat(), "endTime": end.isoformat()}
    packed = _encode_plan(kind="backtest", run_id="legacy", workflow={"workflowId": "frozen"},
                          request=request, start=start, end=end, execution_start=execution_start)
    plan = json.loads(packed[4:])
    assert plan["start"] == int(start.timestamp()) + 1
    assert plan["executionStart"] == int(execution_start.timestamp()) + 1
    assert plan["end"] == int(end.timestamp())
    assert plan["request"] == request


@pytest.mark.parametrize(("timeframe", "start_text", "end_text"), [
    ("5m", "2019-05-06T00:00:00Z", "2025-05-22T23:59:59.999999Z"),
    ("1m", "2020-01-01T00:00:00-05:00", "2026-10-05T23:59:59.999999Z"),
])
def test_audit_retry_encodes_frozen_subsecond_end_without_widening_coverage(timeframe, start_text, end_text):
    start = datetime.fromisoformat(start_text)
    end = datetime.fromisoformat(end_text)
    request = {"symbols": ["MNQ"], "timeframe": timeframe, "startTime": start_text, "endTime": end_text}
    packed = _encode_plan(kind="backtest", run_id="retry", workflow={}, request=request, start=start, end=end,
                          admission=True)
    plan = json.loads(packed[4:])
    assert plan["start"] == int(start.timestamp())
    assert plan["end"] == int(end.timestamp())
    assert plan["request"] == request


def test_plan_retains_long_context_publication_receipts():
    start = datetime(2025, 1, 1, tzinfo=UTC)
    observations = [
        {"timestamp": (start + timedelta(hours=i)).isoformat(),
         "availableAt": (start + timedelta(hours=i + 1)).isoformat()}
        for i in range(7500)
    ]
    plan = {"request": {"execution": {"researchSourceBarCoverage": [
        {"datasetKey": "MNQ|1h", "contextProof": {"observations": observations}},
    ]}}}
    packed = _pack_plan(plan)
    assert Struct("<I").unpack_from(packed)[0] == len(packed) - 4 > 512 * 1024
    assert json.loads(packed[4:]) == plan


@pytest.mark.asyncio
@pytest.mark.parametrize(("native_end", "expected_end"), [
    ("2025-05-15T23:59:59+00:00", "2025-05-15T23:59:59.999999+00:00"),
    ("2025-05-15T23:59:59Z", "2025-05-15T23:59:59.999999+00:00"),
    ("2025-05-16T00:00:00Z", "2025-05-16T00:00:00Z"),
])
async def test_simulation_report_retains_frozen_inclusive_end(monkeypatch, tmp_path, native_end, expected_end):
    start = datetime.fromisoformat("2020-01-01T00:00:00Z")
    end = datetime.fromisoformat("2025-05-15T23:59:59.999999Z")
    request = {"symbols": ["MNQ"], "timeframe": "5m", "startTime": start.isoformat(), "endTime": end.isoformat()}
    process = SimpleNamespace(
        stdin=Mock(drain=AsyncMock()),
        stdout=Mock(readline=AsyncMock(return_value=b"READY 5m\n")),
        stderr=Mock(read=AsyncMock(return_value=b"")),
        wait=AsyncMock(return_value=0),
        returncode=0,
    )
    monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=process))
    raw = {"runId": "retry", "window": {"startTime": start.isoformat(), "endTime": native_end}}
    report_file = tmp_path / "studio-report.json"
    report_file.write_text(json.dumps(raw))

    async def bars(_timeframe):
        yield columns(start)

    report = await run_historical_studio(
        tmp_path / "native", tmp_path, kind="simulation", run_id="retry", workflow={}, request=request,
        start=start, end=end, read_batches=bars,
    )

    packed = process.stdin.write.call_args_list[0].args[0]
    plan = json.loads(packed[4:])
    assert plan["end"] == int(end.timestamp())
    assert plan["request"]["endTime"] == end.isoformat()
    assert report["window"] == {"startTime": start.isoformat(), "endTime": expected_end}
    assert json.loads(report_file.read_text()) == raw


@pytest.mark.asyncio
@pytest.mark.parametrize(("closed", "stderr", "return_code", "error_type", "message"), [
    (True, b"RUST_STUDIO_BAR_INVALID\n", 1, ValueError, "RUST_STUDIO_BAR_INVALID"),
    (True, b"", -9, ValueError, "RUST_STUDIO_PROCESS_FAILED: exitCode=-9"),
    (False, b"", 1, RuntimeError, "the handler is closed"),
])
async def test_native_transport_preserves_child_failure_when_uvloop_pipe_closes(
    monkeypatch, tmp_path, closed, stderr, return_code, error_type, message,
):
    start = datetime(2025, 1, 1, tzinfo=UTC)

    async def bars(_timeframe):
        yield columns(start)

    writer = Mock(drain=AsyncMock(), is_closing=Mock(return_value=closed))
    writer.write.side_effect = [None, RuntimeError("the handler is closed")]
    process = SimpleNamespace(
        stdin=writer,
        stdout=Mock(readline=AsyncMock(return_value=b"READY 5m\n")),
        stderr=Mock(read=AsyncMock(return_value=stderr)),
        wait=AsyncMock(return_value=return_code),
        returncode=return_code,
    )
    monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=process))

    with pytest.raises(error_type, match=message):
        await run_historical_studio(
            tmp_path / "native", tmp_path / "report", kind="backtest", run_id="transport-test",
            workflow={}, request={"symbols": ["MNQ"], "timeframe": "5m"},
            start=start, end=start + timedelta(days=1), read_batches=bars,
        )
    process.wait.assert_awaited()


@pytest.mark.asyncio
async def test_protection_transport_preserves_supplied_average_volume():
    async def rows():
        yield [{"timestamp": datetime(2025, 1, 1, tzinfo=UTC), "open": 100, "high": 101,
                "low": 99, "close": 100, "volume": 120, "averageVolume": 90}]

    writer = Mock(drain=AsyncMock())
    await _write_series(writer, rows(), 60, preserve_close_aliases=True, protection_volume=True)
    batch, metadata, end = (call.args[0] for call in writer.write.call_args_list)
    assert batch[-1] == 64
    assert Struct("<I").unpack_from(metadata)[0] == len(metadata) - 4
    assert json.loads(metadata[4:]) == {"averageVolume": 90}
    assert end == b"\0" * 4


def test_report_readback_requires_the_requested_identity(tmp_path):
    destination = tmp_path / "studio-report.json"
    destination.write_text('{"runId":"different","netPnl":123.45}')
    with pytest.raises(ValueError, match="RUST_STUDIO_REPORT_IDENTITY_MISMATCH"):
        _read_report(tmp_path, "task")
    destination.write_text('{"runId":"task","netPnl":123.45}')
    assert _read_report(tmp_path, "task") == {"runId": "task", "netPnl": 123.45}


def test_model_decoder_reads_native_json_and_checks_its_identity(tmp_path):
    class Report(BaseModel):
        run_id: str = Field(alias="runId")
        net_pnl: float = Field(alias="netPnl")

    (tmp_path / "studio-report.json").write_text('{"runId":"task","netPnl":123.45}')
    report = _read_report(tmp_path, "task", Report.model_validate_json)
    assert report.net_pnl == 123.45
    with pytest.raises(ValueError, match="RUST_STUDIO_REPORT_IDENTITY_MISMATCH"):
        _read_report(tmp_path, "other", Report.model_validate_json)


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", [None, "count", "order"])
async def test_packed_reader_keeps_window_order_and_reference_validation(corruption):
    start = datetime(2025, 3, 9, 6, 50, tzinfo=UTC)
    middle, end = (start + timedelta(minutes=minutes) for minutes in (5, 10))
    labels = (start, middle, end) if corruption != "order" else (start, end, middle)
    batch = columns(*labels).rows
    fields = [*batch.schema.names, *BAR_TIMING_FIELDS, *BAR_CONTEXT_SOURCE_FIELDS]
    batch = batch.replace_schema_metadata({b"ati.read_semantics": BAR_READ_SEMANTICS_VERSION.encode(),
                                          b"ati.requested_fields": json.dumps(fields).encode()})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, batch.schema) as writer:
        writer.write_batch(batch)
    payload = sink.getvalue().to_pybytes()
    checksum = sha256(payload).hexdigest()
    manifest = {
        "startTime": start.isoformat(), "endTime": (end + timedelta(minutes=5)).isoformat(),
        "endExclusive": True, "readSemanticsVersion": BAR_READ_SEMANTICS_VERSION,
        "sourceDatasetVersions": {"MNQ|5m": "v1"}, "sourceManifestHashes": {"MNQ|5m": "source"},
        "references": [{
            "datasetKey": "MNQ|5m", "redisKey": "cloud:studio-md:query:payload:" + checksum,
            "checksum": checksum, "rowCount": 2 if corruption == "count" else 3,
            "metadata": {"chunkStartTime": start.isoformat(), "chunkEndTime": end.isoformat(),
                         "sourceDatasetVersion": "v1", "sourceManifestHash": "source",
                         "readSemanticsVersion": BAR_READ_SEMANTICS_VERSION},
        }],
    }
    pipeline = Mock(execute=AsyncMock())
    client = Mock(mget=AsyncMock(return_value=[payload]), pipeline=Mock(return_value=pipeline))
    reader = StudioMarketDataReferenceReader(Mock(get_client=AsyncMock(return_value=client)))

    async def selected():
        return [item async for item in reader.iter_bar_batches(
            encode_reference_locator(manifest), symbol="MNQ", timeframe="5m", start=middle,
            end=middle + timedelta(microseconds=1), source_version="v1", source_manifest="source", columnar=True,
        )]

    if corruption:
        with pytest.raises(MarketDataReferenceError, match="row count|unordered"):
            await selected()
        pipeline.execute.assert_not_awaited()
    else:
        [packed] = await selected()
        assert isinstance(packed, HistoricalBarColumns)
        assert packed.first == packed.last == middle
        assert len(packed) == 1
        pipeline.execute.assert_awaited_once()
