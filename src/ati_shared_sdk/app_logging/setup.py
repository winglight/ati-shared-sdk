"""Bootstrap logic for configuring project loggers."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from logging.handlers import DatagramHandler, SocketHandler, TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from .config import LoggingConfig
from .context import ContextRequestIdManager, RequestIdFilter

__all__ = ["setup_logging"]

OPTION_TIMING_LOGGER = "ati_shared_sdk.common.options.latency.records"
OPTION_TIMING_RECORD = "_ati_option_timing"


class JSONFormatter(logging.Formatter):
    """A minimal JSON formatter for structured logging."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D401 - inherited
        record_dict: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        if record.exc_info:
            try:
                record_dict["exc_info"] = self.formatException(record.exc_info)
            except (RecursionError, Exception):
                record_dict["exc_info"] = "<exception formatting failed>"
        if record.stack_info:
            try:
                record_dict["stack_info"] = self.formatStack(record.stack_info)
            except (RecursionError, Exception):
                record_dict["stack_info"] = "<stack formatting failed>"
        for key, value in record.__dict__.items():
            if key.startswith("_") or key in record_dict:
                continue
            if key in {"args", "msg"}:
                continue
            try:
                sanitized = self._sanitize(value)
                json.dumps(sanitized, ensure_ascii=False, allow_nan=False)
                record_dict[key] = sanitized
            except (TypeError, ValueError, RecursionError):
                record_dict[key] = self._safe_repr(value)
        sanitized_record = self._sanitize(record_dict)
        try:
            return json.dumps(sanitized_record, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            fallback = {key: self._safe_repr(value) for key, value in record_dict.items()}
            return json.dumps(fallback, ensure_ascii=False)

    def _sanitize(self, value: Any, _seen: set[int] | None = None, _depth: int = 0) -> Any:
        if _seen is None:
            _seen = set()
        if _depth > 20:
            return self._safe_repr(value)
        try:
            is_mapping = isinstance(value, Mapping)
        except RecursionError:
            return "<recursive>"
        try:
            is_collection = isinstance(value, (list, tuple, set, frozenset))
        except RecursionError:
            return "<recursive>"
        try:
            is_sequence = isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
        except RecursionError:
            return "<recursive>"
        if isinstance(value, float):
            if math.isfinite(value):
                return value
            return str(value)
        if is_mapping:
            value_id = id(value)
            if value_id in _seen:
                return "<recursive>"
            _seen.add(value_id)
            return {
                str(key): self._sanitize(sub_value, _seen, _depth + 1)
                for key, sub_value in value.items()
            }
        if is_collection:
            value_id = id(value)
            if value_id in _seen:
                return "<recursive>"
            _seen.add(value_id)
            return [self._sanitize(item, _seen, _depth + 1) for item in value]
        if is_sequence:
            value_id = id(value)
            if value_id in _seen:
                return "<recursive>"
            _seen.add(value_id)
            return [self._sanitize(item, _seen, _depth + 1) for item in value]
        return value

    @staticmethod
    def _safe_repr(value: Any) -> str:
        try:
            return repr(value)
        except RecursionError:
            return "<recursive>"
        except Exception:
            return "<unreprable>"


class StaticFieldFilter(logging.Filter):
    """Inject static fields into every log record."""

    def __init__(self, fields: Mapping[str, object] | None = None) -> None:
        super().__init__()
        self._fields = dict(fields or {})

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401 - inherited
        for key, value in self._fields.items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


class RetainedServiceLogFilter(logging.Filter):
    """Retain option timing alongside ordinary logs at their configured level."""

    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, OPTION_TIMING_RECORD, False):
            return record.levelno >= self.level
        # The same handler can be reached through the service and root loggers.
        if getattr(record, "_ati_option_timing_retained", False):
            return False
        record._ati_option_timing_retained = True  # type: ignore[attr-defined]
        return True


def _coerce_level(level: Any) -> int:
    if isinstance(level, str):
        return logging._nameToLevel.get(level.upper(), logging.INFO)
    return int(level)


def _remove_managed_handlers(logger: logging.Logger) -> None:
    for existing in list(logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass


def setup_logging(config: LoggingConfig) -> logging.Logger:
    """Configure and return a logger for the provided configuration."""

    logging.raiseExceptions = False
    level = _coerce_level(config.level)
    log_path = config.resolve_log_path()
    try:
        log_path.touch(exist_ok=True)
    except Exception:
        pass
    handler = TimedRotatingFileHandler(
        filename=str(log_path),
        when=config.rotation,
        interval=1,
        backupCount=max(config.retention_days, 0),
        encoding="utf-8",
        utc=False,
    )

    manager = ContextRequestIdManager()
    request_id_filter = RequestIdFilter(manager)
    static_field_filter = StaticFieldFilter(config.elk_extra_fields)
    common_filters = (
        request_id_filter,
        static_field_filter,
    )

    def _add_common_filters(target: logging.Handler) -> None:
        """Keep file, console, and ELK filtering behaviour identical."""

        for log_filter in common_filters:
            target.addFilter(log_filter)

    _add_common_filters(handler)

    formatter: logging.Formatter
    if config.json_format:
        formatter = JSONFormatter(**config.formatter_kwargs)
    else:
        default_format = config.formatter_kwargs.get(
            "fmt",
            "%(asctime)s - %(name)s - %(levelname)s - %(request_id)s - %(message)s",
        )
        formatter = logging.Formatter(
            fmt=default_format,
            datefmt=config.formatter_kwargs.get("datefmt"),
        )
    handler.setFormatter(formatter)
    handler.setLevel(min(level, logging.INFO))
    handler.addFilter(RetainedServiceLogFilter(level))

    handler._algo_trader_managed = True  # type: ignore[attr-defined]

    handler_logger_name = config.handler_logger_name or config.module_name
    handler_logger = logging.getLogger(handler_logger_name)
    handler_logger.setLevel(level)
    _remove_managed_handlers(handler_logger)
    handler_logger.addHandler(handler)

    logger = logging.getLogger(config.module_name)
    logger.setLevel(level)
    logger.propagate = True

    for existing in list(logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    for existing in list(root_logger.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            root_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    root_logger.addHandler(handler)

    option_timing = logging.getLogger(OPTION_TIMING_LOGGER)
    for existing in list(option_timing.handlers):
        if getattr(existing, "_algo_trader_managed", False):
            option_timing.removeHandler(existing)
    option_timing.addHandler(handler)

    stream_handler: logging.Handler | None = None
    if config.stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        _add_common_filters(stream_handler)
        stream_handler.setFormatter(formatter)
        stream_handler._algo_trader_managed = True  # type: ignore[attr-defined]
        root_logger.addHandler(stream_handler)

    elk_handler: logging.Handler | None = None
    if config.elk_enabled and config.elk_host and config.elk_port:
        if config.elk_protocol == "udp":
            elk_handler = DatagramHandler(config.elk_host, config.elk_port)
        else:
            elk_handler = SocketHandler(config.elk_host, config.elk_port)
        elk_handler.setLevel(level)
        _add_common_filters(elk_handler)
        elk_handler.setFormatter(formatter)
        elk_handler._algo_trader_managed = True  # type: ignore[attr-defined]
        root_logger.addHandler(elk_handler)

    extra = {
        "log_path": str(Path(log_path)),
        "level": logging.getLevelName(level),
        "stream_enabled": stream_handler is not None,
        "handler_logger": handler_logger_name,
        "elk_enabled": elk_handler is not None,
        "elk_endpoint": (
            f"{config.elk_host}:{config.elk_port}" if elk_handler is not None else None
        ),
    }
    logger.debug("Logger configured", extra=extra)
    return logger
