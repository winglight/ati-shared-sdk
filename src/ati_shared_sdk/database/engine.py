from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import inspect
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .settings import DatabaseSettings

LOGGER = logging.getLogger(__name__)

# SQLAlchemy imports (required for MariaDB/MySQL)
try:
    from sqlalchemy.ext.asyncio import AsyncEngine as SQLAlchemyAsyncEngine
    from sqlalchemy.ext.asyncio import AsyncSession as SQLAlchemyAsyncSession
    from sqlalchemy.ext.asyncio import create_async_engine as sqlalchemy_create_async_engine
    from sqlalchemy import event, text
    from sqlalchemy.exc import ArgumentError
    SQLALCHEMY_AVAILABLE = True
except ImportError:  # pragma: no cover - defensive
    SQLALCHEMY_AVAILABLE = False


if SQLALCHEMY_AVAILABLE:
    def _prepare_sqlalchemy_statement(
        sql: str, parameters: Sequence | None
    ) -> tuple[str, Mapping[str, object]]:
        if parameters is None:
            return sql, {}

        bound_params: dict[str, object] = {}
        parts: list[str] = []
        param_index = 0

        i = 0
        n = len(sql)
        while i < n:
            ch = sql[i]
            if ch == "?":
                key = f"param_{param_index}"
                parts.append(f":{key}")
                try:
                    bound_params[key] = parameters[param_index]
                except IndexError as exc:  # pragma: no cover - defensive
                    raise ValueError("parameter count does not match placeholders") from exc
                param_index += 1
                i += 1
                continue
            if ch == "%" and i + 1 < n and sql[i + 1] == "s":
                key = f"param_{param_index}"
                parts.append(f":{key}")
                try:
                    bound_params[key] = parameters[param_index]
                except IndexError as exc:  # pragma: no cover - defensive
                    raise ValueError("parameter count does not match placeholders") from exc
                param_index += 1
                i += 2
                continue
            parts.append(ch)
            i += 1

        if param_index != len(parameters):  # pragma: no cover - defensive
            raise ValueError("parameter count does not match placeholders")

        return "".join(parts), bound_params


    @dataclass(slots=True)
    class AsyncCursorResult:
        _result: object

        def fetchall(self):
            return self._result.fetchall()

        def fetchone(self):
            return self._result.fetchone()

        @property
        def rowcount(self):
            return self._result.rowcount

        def mappings(self):
            return self._result.mappings()

        @property
        def lastrowid(self) -> int | None:
            return getattr(self._result, "lastrowid", None)


    class AsyncSession:
        def __init__(self, session: SQLAlchemyAsyncSession, *, defer_notifications=False):
            self._session = session
            self._transaction_finalized = False
            self._commit_callbacks = []
            self._defer_notifications = defer_notifications

        def after_commit(self, callback):
            """Schedule a notification only after this transaction commits.

            Notifications must be recoverable from durable application state.
            Their failure cannot turn an already committed effect into an HTTP
            failure or cause a caller to resend a financial command.
            """
            if self._transaction_finalized:
                raise RuntimeError("Transaction has already finished")
            self._commit_callbacks.append(callback)

        async def _committed(self):
            self._transaction_finalized = True
            callbacks, self._commit_callbacks = self._commit_callbacks, []
            for callback in callbacks:
                try:
                    result = callback()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    LOGGER.exception("Committed transaction notification failed; durable replay is required")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            primary_error = exc
            try:
                if not self._transaction_finalized:
                    if exc_type is None:
                        try:
                            await self.commit()
                        except BaseException as error:
                            primary_error = error
                            if not self._transaction_finalized:
                                try:
                                    await self.rollback()
                                except Exception:
                                    LOGGER.exception("Rollback after failed transaction commit failed")
                            raise
                    else:
                        try:
                            await self.rollback()
                        except Exception:
                            # Keep the original SQL/driver error (or cancellation)
                            # so an outer transaction owner can classify it.
                            LOGGER.exception("Rollback after failed transaction failed")
            finally:
                self._commit_callbacks.clear()
                try:
                    await self._session.close()
                except Exception:
                    if primary_error is None:
                        raise
                    LOGGER.exception("Closing failed transaction session failed")

        async def acquire_connection(self) -> None:
            """Check out the session connection before timing a statement separately."""
            await self._session.connection()

        async def execute(self, sql: str, parameters=None):
            statement = sql
            bound_parameters: Mapping[str, object] | None = None

            if parameters is None:
                bound_parameters = {}
            elif isinstance(parameters, Mapping):
                bound_parameters = dict(parameters)
            elif isinstance(parameters, Sequence):
                statement, bound_parameters = _prepare_sqlalchemy_statement(
                    sql, list(parameters)
                )
            else:  # pragma: no cover - defensive
                statement, bound_parameters = _prepare_sqlalchemy_statement(sql, [parameters])

            result = await self._session.execute(text(statement), bound_parameters)
            return AsyncCursorResult(result)

        async def commit(self):
            await self._session.commit()
            # A session bound by engine.begin() does not own that connection's
            # outer transaction. Session.commit() alone cannot publish it.
            if not self._defer_notifications:
                await self._committed()

        async def rollback(self):
            await self._session.rollback()
            self._transaction_finalized = True
            self._commit_callbacks.clear()


    class AsyncEngine:
        def __init__(self, engine: SQLAlchemyAsyncEngine):
            self._engine = engine

        @asynccontextmanager
        async def begin(self):
            session = None
            try:
                async with self._engine.begin() as conn:
                    session = AsyncSession(SQLAlchemyAsyncSession(bind=conn), defer_notifications=True)
                    try:
                        yield session
                    finally:
                        await session._session.close()
                if not session._transaction_finalized:
                    await session._committed()
            finally:
                if session is not None:
                    session._commit_callbacks.clear()

        def session_factory(self):
            def _session_factory():
                session = SQLAlchemyAsyncSession(self._engine)
                return AsyncSession(session)

            return _session_factory

        async def dispose(self):
            class _PoolCloseErrorFilter(logging.Filter):
                def filter(self, record: logging.LogRecord) -> bool:
                    try:
                        msg = record.getMessage()
                    except Exception:
                        return True
                    if "Exception closing connection" in msg:
                        return False
                    if "unable to perform operation" in msg and "handler is closed" in msg:
                        return False
                    return True

            filter_ = _PoolCloseErrorFilter()
            loggers = (
                logging.getLogger("sqlalchemy.pool"),
                logging.getLogger("sqlalchemy.pool.impl.AsyncAdaptedQueuePool"),
            )
            for lg in loggers:
                lg.addFilter(filter_)
            try:
                await self._engine.dispose()
            finally:
                for lg in loggers:
                    try:
                        lg.removeFilter(filter_)
                    except Exception:
                        pass


def _create_sqlite_connection(dsn: str):  # pragma: no cover - legacy stub
	raise RuntimeError("SQLite support has been removed; use MariaDB/MySQL instead.")


def create_async_engine(settings: DatabaseSettings) -> AsyncEngine:
	"""Create an async engine for MariaDB/MySQL using SQLAlchemy."""

	dsn = settings.dsn

	if dsn.startswith("sqlite"):
		raise ValueError("SQLite DSNs are not supported; use MariaDB/MySQL instead.")

	if dsn.startswith(("mariadb://", "mysql://")):
		if not SQLALCHEMY_AVAILABLE:
			raise RuntimeError(
				"SQLAlchemy is required for MariaDB/MySQL connections. "
				"Please install it with: pip install sqlalchemy aiomysql"
			)

		if dsn.startswith("mariadb://"):
			sqlalchemy_dsn = dsn.replace("mariadb://", "mysql+aiomysql://", 1)
		else:
			sqlalchemy_dsn = dsn.replace("mysql://", "mysql+aiomysql://", 1)

		# SQLAlchemy can echo URL parts, query values, or plugin names on failure.
		# Evaluate our options separately and sanitize only construction errors.
		# Raise outside the handler so the unsafe exception is not chained.
		engine_options = settings.engine_options()
		configuration_error_type = None
		try:
			sqlalchemy_engine = sqlalchemy_create_async_engine(
				sqlalchemy_dsn,
				**engine_options,
			)
		except (ArgumentError, ValueError, TypeError) as exc:
			configuration_error_type = type(exc)
		if configuration_error_type is not None:
			raise configuration_error_type(
				"Invalid MariaDB/MySQL connection configuration; "
				"check URL syntax, port, query options, and engine options."
			)
		_install_safe_aiomysql_termination(sqlalchemy_engine)
		_set_mysql_session_timezone(sqlalchemy_engine)

		return AsyncEngine(sqlalchemy_engine)

	# Even a parsed scheme can contain credentials when the input is malformed.
	# Keep this safe at the source for startup tracebacks and all log formatters.
	raise ValueError("Unsupported DSN; use a MariaDB/MySQL URL with mariadb:// or mysql://.")


def _install_safe_aiomysql_termination(sqlalchemy_engine: SQLAlchemyAsyncEngine) -> None:
    """Ignore aiomysql's redundant close on an already closed uvloop transport.

    SQLAlchemy invalidates stale pooled connections before opening a healthy
    replacement.  aiomysql's graceful termination can itself raise when the
    peer has already closed the TCP transport, turning routine stale-connection
    recovery into a noisy pool ERROR.  Only that exact cleanup condition is
    suppressed; all other termination errors still propagate.
    """

    dialect = sqlalchemy_engine.sync_engine.dialect
    terminate = dialect.do_terminate

    def _safe_terminate(connection):  # noqa: ANN001
        try:
            terminate(connection)
        except RuntimeError as exc:
            message = str(exc).lower()
            if "handler is closed" not in message and "tcptransport closed=true" not in message:
                raise
            LOGGER.debug("Ignored redundant aiomysql close for an already closed transport")

    dialect.do_terminate = _safe_terminate


def _set_mysql_session_timezone(sqlalchemy_engine: SQLAlchemyAsyncEngine) -> None:
    """Keep SQL CURRENT_TIMESTAMP semantics aligned with UTC storage rules."""

    @event.listens_for(sqlalchemy_engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, connection_record):  # noqa: ANN001, ARG001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SET time_zone = '+00:00'")
        finally:
            cursor.close()


def create_session_factory(engine: AsyncEngine):
    """Expose a callable producing ``AsyncSession`` instances."""

    return engine.session_factory()


__all__ = [
	"AsyncCursorResult",
	"AsyncEngine",
	"AsyncSession",
	"create_async_engine",
	"create_session_factory",
]
