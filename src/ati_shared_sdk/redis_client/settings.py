"""Configuration primitives for Redis connectivity."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, MutableMapping


@dataclass(slots=True)
class RedisSettings:
    """Typed settings for Redis connections.

    Attributes:
        host: Redis server hostname.
        port: Redis server port.
        db: Logical database index.
        password: Optional password for authentication.
        use_ssl: Whether to establish the connection over SSL/TLS.
        decode_responses: Whether Redis should decode responses to strings.
        socket_timeout: Optional socket timeout for Redis commands.
        socket_connect_timeout: Optional timeout for establishing connections.
        health_check_interval: Interval in seconds for connection health checks.
        retry_enabled: Whether to enable automatic retry on transient errors.
        retry_retries: Number of retry attempts for transient errors.
        retry_backoff_cap: Cap seconds for exponential backoff between retries.
        extra_options: Extra keyword arguments forwarded to the Redis client.
    """

    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: str | None = None
    use_ssl: bool = False
    decode_responses: bool = False
    socket_timeout: float | None = None
    socket_connect_timeout: float | None = None
    health_check_interval: float = 30.0
    retry_enabled: bool = True
    retry_retries: int = 3
    retry_backoff_cap: float = 5.0
    extra_options: MutableMapping[str, Any] = field(default_factory=dict)

    def client_kwargs(self) -> Mapping[str, Any]:
        """Return keyword arguments compatible with ``redis.asyncio.Redis``."""

        options: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "db": self.db,
            "password": self.password,
            "ssl": self.use_ssl,
            "decode_responses": self.decode_responses,
            "health_check_interval": self.health_check_interval,
        }
        if self.socket_timeout is not None:
            options["socket_timeout"] = self.socket_timeout
        if self.socket_connect_timeout is not None:
            options["socket_connect_timeout"] = self.socket_connect_timeout
        options.update(self.extra_options)
        return options
