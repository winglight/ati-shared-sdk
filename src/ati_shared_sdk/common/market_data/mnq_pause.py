"""Versioned quarantine for confirmed 2020 MNQ pause and maintenance labels.

The immutable raw archive remains readable. Never infer a new execution time
from vendor receive time. Project only the exact reviewed rows, before both
session admission and replay. The parent checksum and excluded identities are
inside the new Arrow payload as well as on its reference.
"""
from datetime import datetime, timedelta, UTC
import hashlib
import json
import struct

VERSION = "mnq.cme-pause-quarantine.v2"
# Matched Databento GLBX.MDP3 1m/5m archives and unmodified Studio samples.
# SHA256 of binary64 big-endian (open, high, low, close, volume).
_REVIEWED = {
    "2020-03-30": "6bb490be8d1eff431f81f0833041f27f3ee25da3a1021c078ad826f89c862901",
    "2020-03-31": "8006f39a3d8a8c7e0de7a95039f1be28a4bdc0cecbd1827abde85090a8c14e07",
    "2020-04-01": "dd456520f612c212c77cb000954002933cc101a09beff14451b5f4a7f0b8ff95",
    "2020-04-02": "cb70dd5a13cec90b22609aa18a1396b98dce041941d000705eff1d4369301bf0",
    "2020-06-30": "4a2bb18cfeb032dd3ee659c118c318ee17a9e534b234094f343a251639e323d5",
}
_LABELS = {datetime.fromisoformat(day + "T20:25:00+00:00"): digest for day, digest in _REVIEWED.items()}


# Each off-session hour has exactly one received minute at 21:59 UTC.
# Its independently stored hourly and 5m aggregates have identical OHLCV.
_HOURLY = {
    datetime(2020, 3, 31, 21, tzinfo=UTC): "26591f369b16c9a3b487c22299efcbad96868579579439467cbd66c0dc0b713f",
    datetime(2020, 6, 30, 21, tzinfo=UTC): "e2a10864a257432bff3b2211cadd42784b180a2605359ff329731df3deddabf8",
}
_LABELS.update({ts + timedelta(minutes=55): digest for ts, digest in _HOURLY.items()})
_SERIES = {"MNQ|5m": (_LABELS, timedelta(minutes=5)), "MNQ|1h": (_HOURLY, timedelta(hours=1))}


def applies(key, first, last):
    return key in _SERIES and any(first <= ts <= last for ts in _SERIES[key][0])


def _instant(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("unverified MNQ timestamp")
    return stamp.astimezone(UTC)


def _project(payload, chunk, seen):
    import pyarrow as pa
    from .cme_calendar import cme_equity_matching_sessions

    meta = chunk["metadata"]
    labels, width = _SERIES[chunk["datasetKey"]]
    with pa.ipc.open_stream(payload) as reader:
        table = reader.read_all()
    if table.num_rows != chunk["rowCount"] or not table.num_rows:
        raise ValueError("invalid MNQ source chunk count")
    times = [_instant(x) for x in table["timestamp"].to_pylist()]
    if (times[0] != _instant(meta["chunkStartTime"]) or times[-1] != _instant(meta["chunkEndTime"])
            or any(left >= right for left, right in zip(times, times[1:]))):
        raise ValueError("invalid MNQ source chunk order or bounds")
    excluded = []
    keep = []
    for index, stamp in enumerate(times):
        if stamp not in labels:
            keep.append(index)
            continue
        values = [table[key][index].as_py() for key in ("open","high","low","close","volume")]
        digest = hashlib.sha256(struct.pack(">5d", *values)).hexdigest()
        end = stamp + width
        if (stamp in seen or digest != labels[stamp] or
                ("symbol" in table.column_names and table["symbol"][index].as_py() != "MNQ") or
                cme_equity_matching_sessions("future.MNQ", stamp, end)["sessions"]):
            raise ValueError("MNQ pause quarantine conflict, source review required")
        seen.add(stamp)
        excluded.append({"timestamp": stamp.isoformat(), "ohlcvSha256": digest})
    if not excluded:
        return None
    if not keep:
        raise ValueError("MNQ reference contains only quarantined rows")
    receipt = {"version": VERSION, "parentChecksum": chunk["checksum"],
               "parentRowCount": table.num_rows, "excluded": excluded}
    metadata = dict(table.schema.metadata or {})
    metadata[b"ati.pause_quarantine"] = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    table = table.take(pa.array(keep)).replace_schema_metadata(metadata)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes(), table.num_rows, {
        **meta, "chunkStartTime": times[keep[0]].isoformat(), "chunkEndTime": times[keep[-1]].isoformat(),
        "pauseQuarantine": receipt,
    }


async def project_reference(client, chunk, seen):
    meta = chunk["metadata"]
    if (meta.get("instrumentId") != "future.MNQ" or meta.get("calendar") != "CME_FUTURES"
            or meta.get("adjustmentView") != "raw" or not meta.get("sourceIdentityPinned")
            or meta.get("historicalBarAttestation") or not meta.get("chunkStartTime")
            or not applies(chunk["datasetKey"], _instant(meta["chunkStartTime"]), _instant(meta["chunkEndTime"]))):
        return chunk
    payload = await client._chunk_payload(chunk)
    if hashlib.sha256(payload).hexdigest() != chunk["checksum"]:
        raise ValueError("MNQ source reference checksum mismatch")
    changed = _project(payload, chunk, seen)
    if changed is None:
        return chunk
    output, count, metadata = changed
    checksum = hashlib.sha256(output).hexdigest()
    key = "cloud:studio-md:query:payload:" + checksum
    redis = await client._redis_manager.get_client()
    if not await redis.set(key, output, ex=30*86400):
        raise ValueError("could not persist normalized MNQ chunk")
    return {**chunk, "redisKey": key, "checksum": checksum, "rowCount": count, "metadata": metadata}
