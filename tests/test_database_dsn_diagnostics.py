"""Invalid connection settings must stay safe before any logging formatter runs."""

from __future__ import annotations

import json
import logging
import traceback
from unittest.mock import Mock
from urllib.parse import quote

import pytest

from ati_shared_sdk.app_logging.setup import JSONFormatter
from ati_shared_sdk.database import DatabaseSettings
from ati_shared_sdk.database import engine


USER = "synthetic_user_secret"
PASSWORD = "synthetic_password_secret@:/?#%'\""
TOKEN = "synthetic_token_secret"
USERINFO = f"{USER}:{quote(PASSWORD, safe='')}"
MYSQL = f"mysql://{USERINFO}@example.invalid/db?token={TOKEN}"


def assert_safe_diagnostics(exc: Exception, dsn: object) -> None:
    info = (type(exc), exc, exc.__traceback__)
    record = logging.LogRecord("synthetic-startup", logging.ERROR, __file__, 0,
                               "Database startup failed", (), info)
    rendered = [
        str(exc), repr(exc), "".join(traceback.format_exception(*info)),
        logging.Formatter().format(record), JSONFormatter().format(record),
    ]
    assert json.loads(rendered[-1])["exc_info"]
    for output in rendered:
        for secret in (USER, PASSWORD, quote(PASSWORD, safe=""), TOKEN):
            assert secret not in output
        if isinstance(dsn, str) and dsn:
            assert dsn not in output


@pytest.mark.parametrize("dsn", [
    pytest.param(f'"{MYSQL}"', id="double-quoted-mysql"),
    pytest.param(f"'{MYSQL}'", id="single-quoted-mysql"),
    pytest.param(f"postgres://{USERINFO}@example.invalid/db?token={TOKEN}", id="unknown-scheme"),
    pytest.param(f"{TOKEN}://{USERINFO}@example.invalid/db", id="secret-in-scheme"),
    pytest.param(f"{USER}:{PASSWORD}@example.invalid", id="raw-userinfo"),
    pytest.param(f"{PASSWORD}\n{TOKEN}", id="raw-multiline"),
    pytest.param(f"\n{MYSQL}", id="leading-newline"),
    pytest.param(f"mysql+aiomysql://{USERINFO}@example.invalid/db", id="unsupported-driver"),
    pytest.param(f"mysql:/{USERINFO}@[malformed?token={TOKEN}", id="malformed-uri"),
    pytest.param(f"postgres://{USER}:{PASSWORD}@[broken?token={TOKEN}", id="malformed-userinfo"),
    pytest.param("", id="empty"),
])
def test_unsupported_dsn_has_safe_diagnostics(monkeypatch, dsn):
    driver = Mock(side_effect=AssertionError("must fail before driver creation"))
    monkeypatch.setattr(engine, "sqlalchemy_create_async_engine", driver)
    with pytest.raises(ValueError) as caught:
        engine.create_async_engine(DatabaseSettings(dsn))
    assert_safe_diagnostics(caught.value, dsn)
    assert "Unsupported DSN" in str(caught.value)
    assert "MariaDB/MySQL" in str(caught.value)
    driver.assert_not_called()


def test_none_dsn_preserves_type_error_without_echoing_input():
    with pytest.raises(AttributeError) as caught:
        engine.create_async_engine(DatabaseSettings(None))
    assert_safe_diagnostics(caught.value, None)


@pytest.mark.parametrize("scheme", ["mysql", "mariadb"])
@pytest.mark.parametrize("port", [TOKEN, f"{TOKEN}\n{PASSWORD}"])
def test_malformed_supported_url_preserves_error_type_without_chaining(monkeypatch, scheme, port):
    dsn = f"{scheme}://{USERINFO}@example.invalid:{port}/db"
    with pytest.raises(ValueError) as caught:
        engine.create_async_engine(DatabaseSettings(dsn))
    assert type(caught.value) is ValueError
    assert "Invalid MariaDB/MySQL connection configuration" in str(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert_safe_diagnostics(caught.value, dsn)


@pytest.mark.parametrize("prefix", ["sqlite://", "sqlite+aiosqlite://"])
def test_sqlite_rejection_remains_safe(prefix):
    dsn = f"{prefix}{USERINFO}@example.invalid/db?token={TOKEN}"
    with pytest.raises(ValueError, match="SQLite DSNs are not supported") as caught:
        engine.create_async_engine(DatabaseSettings(dsn))
    assert_safe_diagnostics(caught.value, dsn)


@pytest.mark.parametrize("scheme", ["mysql", "mariadb"])
@pytest.mark.parametrize("query", ["", "&connect_timeout=3&local_infile=0&ssl_check_hostname=true"])
def test_supported_dsn_still_reaches_driver_unchanged_except_scheme(monkeypatch, scheme, query):
    driver_engine = object()
    driver = Mock(return_value=driver_engine)
    termination = Mock()
    timezone = Mock()
    monkeypatch.setattr(engine, "SQLALCHEMY_AVAILABLE", True)
    monkeypatch.setattr(engine, "sqlalchemy_create_async_engine", driver)
    monkeypatch.setattr(engine, "_install_safe_aiomysql_termination", termination)
    monkeypatch.setattr(engine, "_set_mysql_session_timezone", timezone)
    dsn = MYSQL.replace("mysql://", f"{scheme}://", 1) + query
    settings = DatabaseSettings(dsn, pool_size=7)
    result = engine.create_async_engine(settings)
    assert result._engine is driver_engine
    driver.assert_called_once_with(MYSQL.replace("mysql://", "mysql+aiomysql://", 1) + query,
                                   **settings.engine_options())
    termination.assert_called_once_with(driver_engine)
    timezone.assert_called_once_with(driver_engine)


def test_missing_sqlalchemy_keeps_installation_diagnostic(monkeypatch):
    monkeypatch.setattr(engine, "SQLALCHEMY_AVAILABLE", False)
    with pytest.raises(RuntimeError, match="SQLAlchemy is required") as caught:
        engine.create_async_engine(DatabaseSettings(MYSQL))
    assert_safe_diagnostics(caught.value, MYSQL)


def test_non_configuration_engine_errors_are_not_relabelled(monkeypatch):
    original = RuntimeError("Driver unavailable")
    monkeypatch.setattr(engine, "sqlalchemy_create_async_engine", Mock(side_effect=original))
    with pytest.raises(RuntimeError) as caught:
        engine.create_async_engine(DatabaseSettings(MYSQL))
    assert caught.value is original


def test_settings_option_errors_are_not_relabelled(monkeypatch):
    original = ValueError("Invalid pool configuration")
    monkeypatch.setattr(DatabaseSettings, "engine_options", Mock(side_effect=original))
    with pytest.raises(ValueError) as caught:
        engine.create_async_engine(DatabaseSettings(MYSQL))
    assert caught.value is original


@pytest.mark.parametrize("scheme", ["mysql", "mariadb"])
@pytest.mark.parametrize("option", [
    "compress", "connect_timeout", "read_timeout", "write_timeout", "client_flag",
    "local_infile", "use_unicode", "ssl_check_hostname", "async_fallback", "plugin",
])
def test_malformed_query_option_is_safe(monkeypatch, scheme, option):
    from sqlalchemy.exc import NoSuchModuleError
    dsn = MYSQL.replace("mysql://", f"{scheme}://", 1) + f"&{option}={TOKEN}"
    expected_type = NoSuchModuleError if option == "plugin" else ValueError
    with pytest.raises(expected_type) as caught:
        engine.create_async_engine(DatabaseSettings(dsn))
    assert type(caught.value) is expected_type
    assert "query options" in str(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert_safe_diagnostics(caught.value, dsn)


def test_repeated_integer_query_option_preserves_type_error():
    dsn = MYSQL + f"&connect_timeout={TOKEN}&connect_timeout=1"
    with pytest.raises(TypeError) as caught:
        engine.create_async_engine(DatabaseSettings(dsn))
    assert caught.value.__context__ is None
    assert_safe_diagnostics(caught.value, dsn)


def test_engine_option_configuration_failure_still_rejects_with_safe_diagnostic():
    with pytest.raises(TypeError, match="engine options") as caught:
        engine.create_async_engine(DatabaseSettings(MYSQL, pool_size="synthetic_pool_secret"))
    assert "synthetic_pool_secret" not in str(caught.value)
    assert_safe_diagnostics(caught.value, MYSQL)
