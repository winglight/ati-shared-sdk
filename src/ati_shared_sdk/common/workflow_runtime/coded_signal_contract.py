"""Decision payloads and helpers shared by historical Coded Signal runtimes."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo


_OPTION_LATE_CLOSE_UNDERLYINGS = frozenset({"SPY", "QQQ", "IWM"})
_CODED_SIGNAL_ALLOWED_IMPORTS = frozenset({"datetime", "math", "statistics", "zoneinfo"})


def _coded_signal_import(
    name: str,
    globals: Mapping[str, Any] | None = None,
    locals: Mapping[str, Any] | None = None,
    fromlist: Sequence[str] | None = (),
    level: int = 0,
) -> Any:
    if level != 0:
        raise ImportError("relative imports are not allowed in coded signal nodes")
    root_name = name.split(".", 1)[0]
    if root_name not in _CODED_SIGNAL_ALLOWED_IMPORTS:
        raise ImportError(f"module `{name}` is not allowed in coded signal nodes")
    safe_globals = dict(globals or {})
    safe_locals = dict(locals or {})
    safe_fromlist = tuple(fromlist or ())
    return builtins.__import__(name, safe_globals, safe_locals, safe_fromlist, level)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _is_us_equity_option_session(timestamp: Any, symbol: Any = None) -> bool:
    parsed = _parse_timestamp(timestamp)
    if parsed is None:
        return False
    eastern = parsed.astimezone(ZoneInfo("America/New_York"))
    if eastern.weekday() >= 5:
        return False
    start = time(9, 30)
    symbol_token = str(symbol or "").strip().upper()
    end = time(16, 15) if symbol_token in _OPTION_LATE_CLOSE_UNDERLYINGS else time(16, 0)
    current = eastern.time()
    return start <= current <= end


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("%", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _extract_contract_identity(source: Any) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        return {}
    candidates: list[Mapping[str, Any]] = [source]
    for key in ("contractIdentity", "contract_identity", "contract"):
        nested = source.get(key)
        if isinstance(nested, Mapping):
            candidates.append(nested)

    def first_text(*keys: str) -> str | None:
        for candidate in candidates:
            for key in keys:
                value = candidate.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    def first_int(*keys: str) -> int | None:
        for candidate in candidates:
            for key in keys:
                value = candidate.get(key)
                if value is None or isinstance(value, bool):
                    continue
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
        return None

    identity: dict[str, Any] = {}
    sec_type = first_text("secType", "sec_type")
    if sec_type:
        identity["secType"] = sec_type.upper()
        identity["sec_type"] = sec_type.upper()
    exchange = first_text("exchange")
    if exchange:
        identity["exchange"] = exchange
    currency = first_text("currency")
    if currency:
        identity["currency"] = currency
    local_symbol = first_text("localSymbol", "local_symbol", "ibLocalSymbol", "ib_local_symbol")
    if local_symbol:
        identity["localSymbol"] = local_symbol
        identity["local_symbol"] = local_symbol
    contract_id = first_int("contractId", "contract_id", "conId", "con_id", "ibContractId", "ib_contract_id")
    if contract_id is not None:
        identity["contractId"] = contract_id
        identity["contract_id"] = contract_id
    last_trade_date = first_text(
        "lastTradeDate",
        "last_trade_date",
        "lastTradeDateOrContractMonth",
        "expiry",
        "expiration",
    )
    if last_trade_date:
        identity["lastTradeDate"] = last_trade_date
        identity["last_trade_date"] = last_trade_date
    strike = first_text("strike")
    if strike:
        identity["strike"] = strike
    right = first_text("right")
    if right:
        identity["right"] = right.upper()
    underlying_symbol = first_text("underlyingSymbol", "underlying_symbol")
    if underlying_symbol:
        identity["underlyingSymbol"] = underlying_symbol
        identity["underlying_symbol"] = underlying_symbol
    return identity


def _timestamp_to_iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        timestamp = value if value.tzinfo else value.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC).isoformat()
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
        timestamp = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC).isoformat()
    return None


def decision_result(
    *,
    action: str,
    confidence: float,
    latest: Mapping[str, Any],
    reason: str,
    timestamp: Any | None = None,
    trace: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_timestamp = (
        _timestamp_to_iso(timestamp)
        or _timestamp_to_iso(latest.get("timestamp"))
        or _timestamp_to_iso(latest.get("time"))
        or _timestamp_to_iso(latest.get("end"))
        or datetime.now(UTC).isoformat()
    )
    contract_identity = _extract_contract_identity(latest)
    metadata = {"engine": "rules"}
    if contract_identity:
        metadata["contractIdentity"] = contract_identity
    return {
        "type": "decision_result",
        "data": {
            "symbol": latest.get("symbol"),
            "action": action,
            "confidence": confidence,
            "price": latest.get("close"),
            "entryPrice": latest.get("close"),
            "timestamp": resolved_timestamp,
            "reason": reason,
            **contract_identity,
        },
        "meta": metadata,
        "trace": dict(trace or {}),
        "artifacts": {},
        "stats": {"signals": 0 if action == "HOLD" else 1},
    }

def coded_signal_globals() -> dict[str, Any]:
    names = (
        "abs", "all", "any", "min", "max", "sum", "len", "range", "enumerate",
        "getattr", "sorted", "round", "str", "int", "float", "bool", "dict",
        "list", "set", "tuple", "zip", "isinstance", "Exception",
    )
    return {"__builtins__": {**{name: getattr(builtins, name) for name in names}, "__import__": _coded_signal_import}}


def wrap_coded_signal_result(
    result: Any,
    latest: Mapping[str, Any],
    decision_factory: Callable[..., dict[str, Any]] = decision_result,
) -> dict[str, Any]:
    if not isinstance(result, Mapping):
        raise RuntimeError("Coded Signal 必须返回 dict。")
    if isinstance(result.get("data"), Mapping) and isinstance(result.get("type"), str):
        return dict(result)
    action = str(result.get("action") or "HOLD").upper()
    confidence = _coerce_float(result.get("confidence")) or (0.0 if action == "HOLD" else 0.5)
    reason = str(result.get("reason") or "coded_signal")
    wrapped = decision_factory(action=action, confidence=confidence, latest=latest, reason=reason)
    if isinstance(wrapped.get("data"), Mapping):
        wrapped["data"] = {
            **dict(wrapped["data"]),
            **{key: value for key, value in result.items() if key not in {"type", "data"}},
        }
    return wrapped


def coded_signal_feature_latest(payload: Any) -> dict[str, Any]:
    if isinstance(payload, Mapping):
        latest = payload.get("latest")
        if isinstance(latest, Mapping):
            merged = dict(latest)
            symbol = payload.get("symbol")
            if symbol is not None and merged.get("symbol") is None:
                merged["symbol"] = symbol
            return merged
        data = payload.get("data")
        if isinstance(data, Mapping):
            latest = data.get("latest")
            if isinstance(latest, Mapping):
                merged = dict(latest)
                symbol = data.get("symbol")
                if symbol is None:
                    symbol = payload.get("symbol")
                if symbol is not None and merged.get("symbol") is None:
                    merged["symbol"] = symbol
                return merged
    return {}


def coded_signal_helpers(
    latest: Mapping[str, Any],
    decision_factory: Callable[..., dict[str, Any]] = decision_result,
) -> dict[str, Any]:
    return {
        "decision_result": decision_factory,
        "coerce_float": _coerce_float,
        "is_us_equity_option_session": _is_us_equity_option_session,
        "latest": latest,
    }


def coded_signal_restore_inputs(
    inputs: dict[str, Any], raw_bars: bool, market_window: int, market_history: list[dict[str, Any]],
) -> dict[str, Any]:
    def restore_clocks(bars: list[dict[str, Any]]) -> None:
        for bar in bars:
            timestamp = datetime.fromisoformat(bar["timestamp"])
            bar["timestamp"] = timestamp
            bar["time"] = timestamp

    if "bars" in inputs:
        bars = inputs["bars"]
        restore_clocks(bars)
        if market_window:
            market_history.extend(bars)
            del market_history[:-market_window]
            # A script can mutate its own rows without changing subsequent windows.
            inputs["bars"] = [dict(row) for row in market_history]
    if raw_bars and "features" in inputs:
        features = inputs["features"]
        artifacts = features["artifacts"]
        if artifacts["bars"] is None:
            artifacts["bars"] = [dict(row) for row in inputs["bars"]]
        else:
            restore_clocks(artifacts["bars"])
        if (window := features.pop("__atiFeatureWindow", None)) is not None:
            rows = []
            for raw, cells in zip(artifacts["bars"], window["rows"], strict=True):
                row = dict(zip(window["columns"], cells, strict=True))
                row.setdefault("eventTime", row["timestamp"].removesuffix("Z") + "+00:00")
                row.setdefault("availableAt", raw["end"])
                row["timestamp"] = row["eventTime"]
                row["end"] = row["availableAt"]
                for flag in ("isClosed", "closed"):
                    if flag in raw:
                        row[flag] = raw[flag]
                rows.append(row)
            latest = rows[-1]
            features["data"] = {"symbol": latest["symbol"], "latest": dict(latest),
                                "rows": len(rows), "featureRows": rows}
            features["meta"]["featureNames"] = sorted(latest)
    return inputs


def _unwrap_node_output_data(payload: Any) -> Mapping[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if isinstance(data, Mapping):
        return data
    return payload

def _extract_signal_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    for candidate in candidates:
        raw_signals = candidate.get("signals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes)):
            signals = [dict(item) for item in raw_signals if isinstance(item, Mapping)]
            if signals:
                return signals
    for candidate in candidates:
        latest_signal = candidate.get("latestSignal")
        if isinstance(latest_signal, Mapping):
            return [dict(latest_signal)]
    return []


def normalize_trade_signal(raw: Mapping[str, Any], action: str, timestamp: str) -> dict[str, Any]:
    row = dict(raw)
    row_action = str(row.get("action") or row.get("side") or action or "HOLD").upper()
    row["action"] = row_action
    row["side"] = row.get("side") or ("long" if row_action in {"BUY", "EXIT_SHORT"} else "short" if row_action in {"SELL", "EXIT_LONG"} else row_action)
    row["timestamp"] = _timestamp_to_iso(row.get("timestamp") or row.get("time")) or timestamp
    if "entryPrice" not in row and "price" in row:
        row["entryPrice"] = row.get("price")
    return row


def normalize_trade_signals(
    passthrough_rows: Sequence[Mapping[str, Any]],
    data: Mapping[str, Any],
    action: str,
    timestamp: str,
) -> list[dict[str, Any]]:
    signals = [
        normalize_trade_signal(item, action, timestamp)
        for item in passthrough_rows
        if str(item.get("action") or item.get("side") or "").upper() not in {"", "HOLD"}
    ]
    if not passthrough_rows:
        signal = {
            "symbol": data.get("symbol"),
            "action": action,
            "side": action,
            "timestamp": timestamp,
            "entryPrice": data.get("entryPrice") or data.get("price"),
            "reason": data.get("reason"),
            "confidence": data.get("confidence"),
        }
        for key in (
            "signalId",
            "routeKey",
            "routeEpisodeId",
            "producerNodeId",
            "signalRole",
            "intent",
            "source",
            "ownershipBypassReason",
            "contract",
            "direction",
            "secType",
            "underlyingSymbol",
            "executionTarget",
            "metadata",
            "limitPrice",
            "effectiveQuantity",
            "quantityMultiplier",
            "maxSlippageTicks",
            "ttlSeconds",
            "preEntryRisk",
        ):
            if key in data:
                signal[key] = data.get(key)
        signals = [] if action == "HOLD" else [signal]
    return signals


def coded_signal_rows(
    decision: Mapping[str, Any], projection: str, market_label: int | None,
) -> list[dict[str, Any]]:
    payload = decision.get("data") if projection == "$.data" else decision
    data = _unwrap_node_output_data(payload)
    if not isinstance(data, Mapping):
        raise RuntimeError("Trade signal batch requires decision_result.data.")
    action = str(data.get("action") or "HOLD").upper()
    timestamp = _timestamp_to_iso(data.get("timestamp")) or datetime.now(UTC).isoformat()
    signals = _extract_signal_rows(payload)
    if market_label is not None and signals:
        current = datetime.fromtimestamp(market_label, UTC)
        selected = []
        for row in signals:
            # Otherwise preserve the full batch for Studio's normal handling
            # of alternate clocks and scalar results.
            clock = row.get("timestamp")
            if (row.get("barTime") or row.get("bar_time") or row.get("time") or row.get("ts")
                    or type(clock) is not datetime or clock.tzinfo is None):
                break
            if clock == current:
                selected.append(row)
        else:
            if not selected:
                return []
            signals = selected
    return normalize_trade_signals(signals, data, action, timestamp)
