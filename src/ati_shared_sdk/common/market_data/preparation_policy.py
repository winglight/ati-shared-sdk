"""Application-owned preparation authority ports, strict when unconfigured.

The SDK validates evidence but cannot establish a Cloud research owner or grant
ordinary-backtest missing-data exceptions. A service adapter supplies those
checks; standalone ML's strict pinned reads need neither exception.
"""
from typing import Callable, Any

_is_native: Callable[[Any], bool] = lambda request: False
_child_identity: Callable[[Any], Any] = lambda request: None


def configure(*, is_native, child_identity):
    global _is_native, _child_identity
    _is_native, _child_identity = is_native, child_identity


def is_native_backtest(request):
    return _is_native(request)


def research_child_run_identity(request):
    return _child_identity(request)
