"""Deterministic read-only projections shared by historical-run reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo


def _field(record: Any, *names: str) -> Any:
    if isinstance(record, Mapping):
        for name in names:
            if name in record:
                return record[name]
        return None
    for name in names:
        if hasattr(record, name):
            return getattr(record, name)
    return None


def _new_stats_bucket() -> dict[str, Any]:
    return {
        "count": 0,
        "totalPnl": 0.0,
        "sideStats": {
            "buy": {"count": 0, "totalPnl": 0.0},
            "sell": {"count": 0, "totalPnl": 0.0},
        },
    }


def _add_record(bucket: dict[str, Any], record: Any) -> None:
    pnl = float(_field(record, "pnl") or 0.0)
    bucket["count"] = int(bucket["count"]) + 1
    bucket["totalPnl"] = float(bucket["totalPnl"]) + pnl
    raw_side = str(_field(record, "side") or "").strip().upper()
    side = "buy" if raw_side in {"LONG", "BUY"} else "sell" if raw_side in {"SHORT", "SELL"} else None
    if side is not None:
        side_bucket = bucket["sideStats"][side]
        side_bucket["count"] = int(side_bucket["count"]) + 1
        side_bucket["totalPnl"] = float(side_bucket["totalPnl"]) + pnl


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    def finalize(values: Mapping[str, Any]) -> dict[str, Any]:
        count = int(values["count"])
        total_pnl = round(float(values["totalPnl"]), 6)
        return {
            "count": count,
            "totalPnl": total_pnl,
            "averagePnl": round(total_pnl / count, 6) if count else 0.0,
        }

    return {
        **finalize(bucket),
        "sideStats": {
            side: finalize(values)
            for side, values in bucket["sideStats"].items()
        },
    }


def build_exit_method_stats(records: Sequence[Any]) -> list[dict[str, Any]]:
    """Aggregate closed orders by their most specific persisted exit method."""

    totals: dict[str, dict[str, Any]] = {}
    for record in records:
        method = str(
            _field(record, "eeRuleId", "ee_rule_id")
            or _field(record, "exitReason", "exit_reason")
            or "unknown"
        )
        current = totals.setdefault(method, _new_stats_bucket())
        _add_record(current, record)
    return [
        {
            "exitMethod": method,
            **_finalize_bucket(values),
        }
        for method, values in sorted(totals.items())
    ]


def build_entry_session_stats(
    records: Sequence[Any],
    *,
    timezone_name: str = "America/New_York",
) -> list[dict[str, Any]]:
    """Split entries into US RTH and the exhaustive ETH complement."""

    market_zone = ZoneInfo(timezone_name)
    totals: dict[str, dict[str, Any]] = {
        "RTH": _new_stats_bucket(),
        "ETH": _new_stats_bucket(),
    }
    for record in records:
        entry_time = _field(record, "entryTime", "entry_time")
        if isinstance(entry_time, str):
            entry_time = datetime.fromisoformat(entry_time.replace("Z", "+00:00"))
        if not isinstance(entry_time, datetime):
            raise ValueError("entry session statistics require a valid entry time")
        if entry_time.tzinfo is None:
            entry_time = entry_time.replace(tzinfo=UTC)
        local_entry = entry_time.astimezone(market_zone)
        local_time = local_entry.time().replace(tzinfo=None)
        session = (
            "RTH"
            if local_entry.weekday() < 5 and time(9, 30) <= local_time < time(16, 0)
            else "ETH"
        )
        _add_record(totals[session], record)

    return [
        {
            "session": session,
            **_finalize_bucket(values),
        }
        for session, values in totals.items()
    ]


__all__ = ["build_entry_session_stats", "build_exit_method_stats"]
