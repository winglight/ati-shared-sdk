from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping as MappingABC, Sequence
from inspect import isawaitable
from typing import Any

from .engine import AsyncCursorResult, AsyncSession
from .settings import RetryPolicy

SessionFactory = Callable[[], AsyncSession]


class BaseRepository:
    """Provide convenience helpers for database access with retry support."""

    def __init__(
        self,
        session_factory: SessionFactory,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._retry_policy = retry_policy or RetryPolicy()

    @property
    def session_factory(self) -> SessionFactory:
        return self._session_factory

    async def execute(
        self,
        sql: str,
        parameters: Sequence | None = None,
        *,
        commit: bool = True,
    ) -> AsyncCursorResult:
        return await self._run(sql, parameters, commit=commit)

    async def fetch_all(self, sql: str, parameters: Sequence | None = None) -> list:
        async def _consume_all(result: AsyncCursorResult) -> list[MappingABC[str, Any]]:
            return await self._consume(result, many=True)

        return await self._run(sql, parameters, commit=False, consumer=_consume_all)

    async def fetch_one(self, sql: str, parameters: Sequence | None = None):
        async def _consume_one(result: AsyncCursorResult) -> MappingABC[str, Any] | None:
            rows = await self._consume(result, many=False)
            if not rows:
                return None
            return rows[0]

        return await self._run(sql, parameters, commit=False, consumer=_consume_one)

    async def _consume(self, result, *, many: bool) -> list[MappingABC[str, Any]]:
        """Normalize DB-API rows to plain mappings."""

        if hasattr(result, "mappings"):
            mapping_result = result.mappings()

            if many:
                rows = mapping_result.all()
                if isawaitable(rows):
                    rows = await rows
            else:
                first = mapping_result.first()
                if isawaitable(first):
                    first = await first
                rows = [] if first is None else [first]
            return [dict(row) for row in rows]

        fetch = result.fetchall if many else result.fetchone
        if many:
            raw_rows = fetch()
        else:
            single = fetch()
            raw_rows = [] if single is None else [single]

        if not raw_rows:
            return []

        description = getattr(result, "description", None)
        column_names = [col[0] for col in description or [] if col]

        normalized: list[MappingABC[str, Any]] = []
        for raw in raw_rows:
            if raw is None:
                continue
            if isinstance(raw, MappingABC):
                normalized.append(dict(raw))
                continue
            if hasattr(raw, "_mapping"):
                normalized.append(dict(raw._mapping))
                continue
            if hasattr(raw, "keys") and callable(getattr(raw, "keys")):
                keys = list(raw.keys())
                normalized.append({key: raw[key] for key in keys})
                continue
            if column_names:
                normalized.append({column_names[idx]: value for idx, value in enumerate(raw)})
                continue
            normalized.append({str(idx): value for idx, value in enumerate(raw)})

        return normalized

    async def _run(
        self,
        sql: str,
        parameters: Sequence | None,
        *,
        commit: bool,
        consumer: Callable[[AsyncCursorResult], Awaitable[Any]] | None = None,
    ) -> Any:
        delays = self._retry_policy.delays() or [0.0]
        attempt = 0
        while True:
            try:
                async with self._session_factory() as session:
                    result = await session.execute(sql, tuple(parameters or ()))
                    output: Any = result
                    if consumer is not None:
                        output = await consumer(result)
                    if commit:
                        await session.commit()
                    return output
            except Exception:  # noqa: BLE001
                delay = delays[min(attempt, len(delays) - 1)]
                attempt += 1
                if attempt >= len(delays):
                    raise
                if delay:
                    await asyncio.sleep(delay)


__all__ = ["BaseRepository"]
