from __future__ import annotations

import pytest

from ati_shared_sdk.database.engine import _install_safe_aiomysql_termination


class _Dialect:
    def __init__(self, error: RuntimeError) -> None:
        self.error = error

    def do_terminate(self, _connection: object) -> None:
        raise self.error


class _SyncEngine:
    def __init__(self, dialect: _Dialect) -> None:
        self.dialect = dialect


class _Engine:
    def __init__(self, dialect: _Dialect) -> None:
        self.sync_engine = _SyncEngine(dialect)


def test_aiomysql_termination_ignores_already_closed_uvloop_transport() -> None:
    dialect = _Dialect(RuntimeError("unable to perform operation on <TCPTransport closed=True>; the handler is closed"))
    engine = _Engine(dialect)

    _install_safe_aiomysql_termination(engine)  # type: ignore[arg-type]

    dialect.do_terminate(object())


def test_aiomysql_termination_preserves_unrelated_runtime_errors() -> None:
    dialect = _Dialect(RuntimeError("unexpected termination failure"))
    engine = _Engine(dialect)
    _install_safe_aiomysql_termination(engine)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="unexpected termination failure"):
        dialect.do_terminate(object())
