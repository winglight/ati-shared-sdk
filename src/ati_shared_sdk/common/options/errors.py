"""Stable errors shared by the independent options boundaries."""

from __future__ import annotations


class OptionDomainError(ValueError):
    def __init__(self, code: str, message: str, path: str = "", *, status: int = 422):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.path, self.status = code, message, path, status

    def response(self, correlation_id: str, *, current_version: int | None = None) -> dict:
        return {"error": {
            "code": self.code, "message": self.message,
            "field_errors": [{"path": self.path, "code": self.code, "message": self.message}],
            "retryable": False, "correlation_id": correlation_id,
            "current_version": current_version, "next_action": "Review the rejected input and retry.",
        }}


def require(condition: bool, code: str, message: str, path: str = "") -> None:
    if not condition:
        raise OptionDomainError(code, message, path)
