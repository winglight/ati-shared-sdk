"""Configuration objects used by the logging utilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional, Union

LogLevel = Union[int, str]
RotationPolicy = Literal[
    "S",
    "M",
    "H",
    "D",
    "midnight",
    "W0",
    "W1",
    "W2",
    "W3",
    "W4",
    "W5",
    "W6",
]


@dataclass
class LoggingConfig:
    """Configuration required to bootstrap a module logger.

    Attributes
    ----------
    module_name:
        Name of the module/service using the logger. The same value is used to
        create or retrieve the :class:`logging.Logger` instance.
    log_dir:
        Base directory that will contain the log files. The directory is
        created automatically when the logger is configured.
    level:
        Logging level for the created logger. Accepts both numeric and string
        representations supported by :mod:`logging`.
    rotation:
        Policy passed to :class:`logging.handlers.TimedRotatingFileHandler` to
        control how log files are rotated. Defaults to ``"midnight"``.
    retention_days:
        Number of rotated log files to retain. Effectively the ``backupCount``
        passed to the file handler.
    json_format:
        When ``True`` (default) the logger emits JSON-formatted entries. When
        ``False`` it uses a standard text formatter.
    stream:
        When ``True`` an additional :class:`logging.StreamHandler` targeting
        ``sys.stderr`` is attached for convenience in development.
    handler_logger_name:
        Optional name of the logger that should own the file/stream handlers.
        When provided the module logger propagates records to this logger so
        that shared hierarchies (e.g. ``src.market_data``) can handle
        structured logging without duplicating configuration for every module.
    """

    module_name: str
    log_dir: Union[str, Path]
    level: LogLevel = "INFO"
    rotation: RotationPolicy = "midnight"
    retention_days: int = 7
    json_format: bool = True
    stream: bool = False
    handler_logger_name: Optional[str] = None
    formatter_kwargs: dict[str, object] = field(default_factory=dict)
    elk_enabled: bool = False
    elk_host: Optional[str] = None
    elk_port: Optional[int] = None
    elk_protocol: Literal["tcp", "udp"] = "tcp"
    elk_extra_fields: dict[str, object] = field(default_factory=dict)

    def resolve_log_path(self) -> Path:
        """Return the log file path for the configured module."""

        directory = Path(self.log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{self.module_name}.log"


__all__ = ["LoggingConfig"]
