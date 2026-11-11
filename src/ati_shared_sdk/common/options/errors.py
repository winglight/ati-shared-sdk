"""Stable errors shared by the independent options boundaries."""

from __future__ import annotations


class OptionDomainError(ValueError):
    def __init__(self, code: str, message: str, path: str = "", *, status: int = 422, next_action: str | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.path, self.status = code, message, path, status
        # These hints survive peers that preserve only code/message/status.
        # They do not grant retry authority: every envelope remains false.
        hints = {
            "BROKER_OPTIONS_TRANSPORT_UNAVAILABLE": "Check Runner connectivity and matching service diagnostics. No automatic retry is authorized; verify any state-changing outcome before retrying.",
            "OPTION_CATALOG_BUSY": "Wait for the active native read to finish. Check operation status before explicitly retrying; do not repeatedly resubmit commands.",
        }
        self.next_action = next_action or hints.get(code, "Review the rejected input and retry.")

    def response(self, correlation_id: str, *, current_version: int | None = None) -> dict:
        return {"error": {
            "code": self.code, "message": self.message,
            "field_errors": [{"path": self.path, "code": self.code, "message": self.message}],
            "retryable": False, "correlation_id": correlation_id,
            "current_version": current_version, "next_action": self.next_action,
        }}


def require(condition: bool, code: str, message: str, path: str = "") -> None:
    if not condition:
        raise OptionDomainError(code, message, path)

