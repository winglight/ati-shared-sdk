"""Shared LLM result types used by local and remote callers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

__all__ = ["LlmRunResult"]


@dataclass(slots=True, frozen=True)
class LlmRunResult:
    ok: bool
    text: str | None = None
    json_payload: Any = None
    error: str | None = None
    duration_ms: float | None = None
    model: str | None = None
    log_id: str | None = None
    request_payload: Mapping[str, Any] | None = None
    response_payload: Mapping[str, Any] | None = None
    token_usage: Mapping[str, Any] | None = None
    provider_id: str | None = None
    continuation: Mapping[str, Any] | None = None
