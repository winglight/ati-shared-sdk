import os
from dataclasses import dataclass, field
from typing import Mapping


@dataclass(slots=True, frozen=True)
class RetryPolicy:
    """Retry settings for transient database errors."""

    attempts: int = 3
    base_delay: float = 0.2
    max_delay: float = 1.0

    def delays(self) -> list[float]:
        """Return incremental backoff delays capped at ``max_delay``."""

        delays: list[float] = []
        delay = self.base_delay
        for _ in range(max(self.attempts, 0)):
            delays.append(min(delay, self.max_delay))
            delay = min(delay * 2, self.max_delay)
        return delays


@dataclass(slots=True, frozen=True)
class DatabaseSettings:
    """Settings object encapsulating MariaDB connectivity options."""

    dsn: str
    pool_size: int = 5
    max_overflow: int = 10
    pool_recycle: int = 1_800
    echo: bool = False
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)

    @classmethod
    def from_env(
        cls,
        prefix: str = "MARIADB_",
        env: Mapping[str, str] | None = None,
    ) -> "DatabaseSettings":
        """Construct settings from environment variables."""

        # All services use one canonical database URL key.
        source = env or os.environ
        dsn = source.get("MARIADB_URL")
        if not dsn:
            raise ValueError("MARIADB_URL environment variable is required")

        # Parse other optional settings
        kwargs: dict[str, object] = {"dsn": dsn}
        
        mapping = {
            "pool_size": int,
            "max_overflow": int,
            "pool_recycle": int,
            "echo": _parse_bool,
        }
        
        for cfg_field, caster in mapping.items():
            env_key = f"{prefix}{cfg_field.upper()}"
            value = source.get(env_key)
            if value is not None and value != "":
                kwargs[cfg_field] = caster(value)
        
        return cls(**kwargs)  # type: ignore[arg-type]

    def engine_options(self) -> dict[str, object]:
        """Map SQLAlchemy engine keyword arguments derived from settings."""

        return {
            "echo": self.echo,
            "pool_size": self.pool_size,
            "max_overflow": self.max_overflow,
            "pool_recycle": self.pool_recycle,
            "pool_pre_ping": True,
        }


def _parse_bool(value: str) -> bool:
    """Parse boolean value from string."""
    truthy = {"1", "true", "yes", "on", "y", "t"}
    falsy = {"0", "false", "no", "off", "n", "f"}
    lowered = value.strip().lower()
    if lowered in truthy:
        return True
    if lowered in falsy:
        return False
    raise ValueError(f"Unable to parse boolean value from '{value}'")
