"""Logging handler that forwards warning/error logs into audit collector."""

from __future__ import annotations

import logging
import traceback
import uuid
from typing import Any

from .audit import AuditEventReporter

__all__ = ["install_audit_log_handler"]

_RESERVED_LOG_KEYS = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "message",
    "asctime",
}

_NON_AUDIT_LOG_EVENTS = {
    "market_data.subscription.stale",
}
_NON_AUDIT_LOG_MESSAGE_FRAGMENTS = (
    "blocked loop for",
    "strategy stream recovery requested",
)


def _safe_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or token == "-":
        return None
    return token[:1024]


def _derive_stage_from_event_name(name: str | None) -> str | None:
    token = (name or "").strip().lower()
    if not token:
        return None
    if token.startswith("strategy.market_data.") or token.startswith("market_data."):
        return "market_data_pipeline"
    if token.startswith("strategy.risk.") or token.startswith("risk."):
        return "risk_pipeline"
    if token.startswith("strategy.order.") or token.startswith("order."):
        return "order_pipeline"
    if token.startswith("strategy.signal.") or token.startswith("strategy.stream."):
        return "strategy_pipeline"
    if token.startswith("strategy.performance.") or token.startswith("performance."):
        return "performance"
    if token.startswith("broker.") or token.startswith("ib."):
        return "broker_connectivity"
    return None


def _extract_record_extra(record: logging.LogRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in record.__dict__.items():
        if key in _RESERVED_LOG_KEYS or key.startswith("_"):
            continue
        if key == "request_id":
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            payload[key] = value
            continue
        if isinstance(value, dict):
            payload[key] = value
            continue
        if isinstance(value, (list, tuple)):
            payload[key] = list(value)
            continue
        payload[key] = repr(value)[:1024]
    return payload


def _derive_stage_from_logger(name: str) -> str:
    token = (name or "").lower()
    if "market" in token or "subscription" in token or "dom" in token:
        return "market_data_pipeline"
    if "order" in token:
        return "order_pipeline"
    if "risk" in token:
        return "risk_pipeline"
    if "strategy" in token:
        return "strategy_pipeline"
    if "broker" in token or "ib" in token:
        return "broker_connectivity"
    if "perf" in token or "pnl" in token:
        return "performance"
    return "infra"


class _AuditLogForwardHandler(logging.Handler):
    def __init__(self, reporter: AuditEventReporter, *, service: str) -> None:
        super().__init__(level=logging.WARNING)
        self._reporter = reporter
        self._service = service
        self._in_emit = False

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - exercised via integration
        if self._in_emit:
            return
        if record.levelno < logging.WARNING:
            return
        if record.name.startswith(("httpx", "uvicorn.access", "ati_shared_sdk.common.audit")):
            return
        reporter = self._reporter
        if not reporter.enabled:
            return

        message = record.getMessage()
        event_name = "log.warning" if record.levelno < logging.ERROR else "log.error"
        raw_event_name = _safe_text(getattr(record, "event", None))
        if raw_event_name:
            event_name = raw_event_name
        message_lower = message.lower()
        if event_name in _NON_AUDIT_LOG_EVENTS:
            return
        if any(fragment in message_lower for fragment in _NON_AUDIT_LOG_MESSAGE_FRAGMENTS):
            return
        correlation_id = _safe_text(getattr(record, "correlation_id", None))
        if correlation_id is None:
            correlation_id = _safe_text(getattr(record, "request_id", None))
        upstream_event_id = _safe_text(getattr(record, "upstream_event_id", None))

        extra_payload = _extract_record_extra(record)
        stage = _derive_stage_from_event_name(event_name) or _derive_stage_from_logger(record.name)
        strategy_id = None
        symbols: list[str] = []
        for key in ("strategy_id", "strategy"):
            candidate = extra_payload.get(key)
            if isinstance(candidate, str) and candidate.strip():
                strategy_id = candidate.strip()
                break
        symbol_candidate = extra_payload.get("symbol")
        if isinstance(symbol_candidate, str) and symbol_candidate.strip():
            symbols.append(symbol_candidate.strip().upper())
        payload_candidate = extra_payload.get("payload")
        if isinstance(payload_candidate, dict):
            payload_strategy = payload_candidate.get("strategy_id") or payload_candidate.get("strategy_name")
            if strategy_id is None and isinstance(payload_strategy, (str, int)):
                strategy_id = str(payload_strategy)
            payload_symbol = payload_candidate.get("symbol")
            if isinstance(payload_symbol, str) and payload_symbol.strip():
                symbols.append(payload_symbol.strip().upper())

        dedup_symbols: list[str] = []
        for symbol in symbols:
            if symbol not in dedup_symbols:
                dedup_symbols.append(symbol)
        if correlation_id is None:
            correlation_id = f"log-trace:{self._service}:{uuid.uuid4().hex[:12]}"

        extra_params: dict[str, Any] = {
            "logger": record.name,
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
            "request_id": _safe_text(getattr(record, "request_id", None)),
        }
        if record.exc_info:
            extra_params["exception"] = "".join(traceback.format_exception(*record.exc_info))[-6000:]
        if record.stack_info:
            extra_params["stack"] = str(record.stack_info)[-6000:]
        if extra_payload:
            extra_params.update(extra_payload)

        try:
            self._in_emit = True
            reporter.emit_nowait(
                event_name=event_name,
                stage=stage,
                level="warn" if record.levelno < logging.ERROR else "error",
                correlation_id=correlation_id,
                upstream_event_id=upstream_event_id,
                strategy_id=strategy_id,
                symbols=dedup_symbols,
                params={
                    "service": self._service,
                    "message": message,
                    **extra_params,
                },
            )
        finally:
            self._in_emit = False


def install_audit_log_handler(
    reporter: AuditEventReporter | None,
    *,
    service: str,
    logger: logging.Logger | None = None,
) -> None:
    if reporter is None or not reporter.enabled:
        return
    target_logger = logger or logging.getLogger()
    marker = f"_audit_log_handler_installed_{service}"
    if getattr(target_logger, marker, False):
        return
    handler = _AuditLogForwardHandler(reporter, service=service)
    target_logger.addHandler(handler)
    setattr(target_logger, marker, True)

