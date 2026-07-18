"""Context helpers for propagating request identifiers in logs."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator, Optional

__all__ = [
    "ContextRequestIdManager",
    "RequestIdFilter",
    "bind_request_id",
    "reset_request_id",
]


_request_id_var: ContextVar[Optional[str]] = ContextVar("request_id", default=None)


class ContextRequestIdManager:
    """Manage the request identifier stored in the current context."""

    def set_request_id(self, request_id: str) -> Token[Optional[str]]:
        return _request_id_var.set(request_id)

    def get_request_id(self) -> Optional[str]:
        return _request_id_var.get()

    def clear(self) -> None:
        _request_id_var.set(None)

    def reset(self, token: Token[Optional[str]]) -> None:
        _request_id_var.reset(token)


class RequestIdFilter(logging.Filter):
    """Inject the current request identifier into log records."""

    def __init__(self, manager: Optional[ContextRequestIdManager] = None) -> None:
        super().__init__()
        self._manager = manager or ContextRequestIdManager()

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401 - inherited
        request_id = self._manager.get_request_id()
        record.request_id = request_id or "-"
        return True


_manager = ContextRequestIdManager()


@contextmanager
def bind_request_id(request_id: str) -> Iterator[None]:
    """Context manager that binds a request identifier for the duration."""

    token = _request_id_var.set(request_id)
    try:
        yield
    finally:
        _request_id_var.reset(token)


def reset_request_id() -> None:
    """Clear the request identifier from the current context."""

    _manager.clear()
