"""Request-governor contracts shared by LLM callers and providers."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterator, Mapping, Protocol


LlmRequestStateObserver = Callable[
    [Mapping[str, Any]], Awaitable[None] | None
]


@dataclass(slots=True, frozen=True)
class LlmRequestContext:
    """Scheduling metadata propagated into background LLM tasks."""

    priority: str = "interactive"
    observer: LlmRequestStateObserver | None = field(default=None, compare=False)


@dataclass(slots=True, frozen=True)
class LlmRequestPermit:
    """Opaque permit returned by a request governor."""

    provider_id: str
    token: str
    scope_key: str
    acquired_at_ms: int
    metadata: Mapping[str, Any] = field(default_factory=dict)


class LlmRequestGovernorUnavailableError(RuntimeError):
    """Raised when a protected provider cannot safely acquire a request slot."""


class LlmRequestGovernor(Protocol):
    async def acquire(
        self,
        *,
        provider_id: str,
        provider_url: str,
        module: str,
        request_id: str | None,
        priority: str,
        observer: LlmRequestStateObserver | None,
    ) -> LlmRequestPermit | None: ...

    async def release(
        self,
        permit: LlmRequestPermit,
        *,
        outcome: str,
        retry_after_seconds: int | None,
        observer: LlmRequestStateObserver | None,
    ) -> None: ...

    def policy_payload(self) -> Mapping[str, Any]: ...


_REQUEST_CONTEXT: ContextVar[LlmRequestContext] = ContextVar(
    "ati_llm_request_context",
    default=LlmRequestContext(),
)


def current_llm_request_context() -> LlmRequestContext:
    return _REQUEST_CONTEXT.get()


@contextmanager
def llm_request_context(
    *,
    priority: str,
    observer: LlmRequestStateObserver | None = None,
) -> Iterator[None]:
    """Apply scheduling metadata to this task and child tasks it creates."""

    normalized = "background" if str(priority).lower() == "background" else "interactive"
    token = _REQUEST_CONTEXT.set(
        LlmRequestContext(priority=normalized, observer=observer)
    )
    try:
        yield
    finally:
        _REQUEST_CONTEXT.reset(token)
