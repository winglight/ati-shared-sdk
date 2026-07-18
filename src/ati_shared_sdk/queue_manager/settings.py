"""Queue manager configuration objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

__all__ = ["RetryPolicy", "QueueSettings"]


@dataclass(slots=True, frozen=True)
class RetryPolicy:
    """Retry configuration for queue message handling."""

    max_attempts: int = 5
    base_delay: float = 0.5
    multiplier: float = 2.0
    max_delay: float = 30.0

    def delay_for(self, attempt: int) -> float:
        """Return the delay (in seconds) before retrying ``attempt``."""

        if attempt <= 0:
            return 0.0
        delay = self.base_delay * (self.multiplier ** (attempt - 1))
        return min(delay, self.max_delay)


@dataclass(slots=True, frozen=True)
class QueueSettings:
    """Settings describing queue behaviour and retry characteristics."""

    name: str
    max_size: int = 0
    visibility_timeout: timedelta = field(
        default_factory=lambda: timedelta(seconds=30)
    )
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)

    def copy_with(
        self,
        *,
        name: str | None = None,
        max_size: int | None = None,
        visibility_timeout: timedelta | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> "QueueSettings":
        """Return a clone with selected attributes replaced."""

        return QueueSettings(
            name=name or self.name,
            max_size=self.max_size if max_size is None else max_size,
            visibility_timeout=
            self.visibility_timeout if visibility_timeout is None else visibility_timeout,
            retry_policy=self.retry_policy if retry_policy is None else retry_policy,
        )
