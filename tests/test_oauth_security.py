from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.oauth_security import (
    configured_origin,
    consume_code,
    family_active,
    pkce_s256,
    refresh_transition,
    same_binding,
    valid_pkce_verifier,
    valid_redirect_uri,
)
from ati_shared_sdk.common.options.local_mcp import TOOLS
from ati_shared_sdk.common.options.oauth_scopes import TOOL_SCOPES, required_scopes
from ati_shared_sdk.common.license_state import LocalLicenseManager


def test_s256_official_vector():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert pkce_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert valid_pkce_verifier(verifier)
    for value in ("a" * 42, "a" * 129, " " * 43, "é" * 43, None):
        assert not valid_pkce_verifier(value)


@pytest.mark.parametrize(
    "uri",
    [
        "https://example.test/cb?keep=%2f",
        "http://127.0.0.1:5544/cb",
        "http://[::1]:5544/cb",
        "https://localhost/cb",
    ],
)
def test_valid_redirects(uri):
    assert valid_redirect_uri(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "http://remote.test",
        "https://user:secret@example.test/cb",
        "https://example.test/#x",
        "https://example.test/回调",
        "https://example.test:bad/cb",
        "https://example.test/\\evil",
        "javascript:alert(1)",
        "https:///missing-host",
        "https://example.test/\npath",
        "https://example.test/cb#",
        "https://example.test:",
    ],
)
def test_invalid_redirects(uri):
    assert not valid_redirect_uri(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "HTTPS://example.test",
        "https://EXAMPLE.test",
        "https://example.test/",
        "https://example.test?x=1",
        "https://example.test/path",
        "https://example.test?",
        "https://example.test#",
        "https://example.test:",
    ],
)
def test_origin_is_explicit_canonical(uri):
    with pytest.raises(ValueError):
        configured_origin(uri)


def test_origin_and_unicode_binding():
    assert configured_origin("https://example.test:5544") == "https://example.test:5544"
    assert same_binding(
        {"clientId": "a", "resource": "https://test/回调"},
        client_id="a",
        resource="https://test/回调",
    )


def test_code_atomic_transition_contract():
    record = dict(
        status="active",
        clientId="c",
        resource="r",
        redirectUri="u",
        codeChallengeMethod="S256",
        codeChallenge=pkce_s256("v" * 43),
    )
    assert consume_code(
        record, now=1, expires=2, client_id="c", resource="r", redirect_uri="u", verifier="v" * 43
    )
    assert record["status"] == "rejected"  # owner marks used ONLY after qualification
    assert not consume_code(
        record, now=1, expires=2, client_id="c", resource="r", redirect_uri="u", verifier="v" * 43
    )


def test_refresh_binding_precedes_family_replay():
    item = dict(status="active", refreshStatus="used", clientId="c", resource="r", familyId="f")
    assert (
        refresh_transition(item, tokens=[item], now=1, expires=2, client_id="foreign", resource="r")
        == "invalid"
    )
    assert (
        refresh_transition(item, tokens=[item], now=1, expires=2, client_id="c", resource="r")
        == "replay"
    )
    assert not family_active([dict(item, refreshStatus="revoked")], "f")


def test_all_native_tools_explicit_and_unknowns_fail_closed():
    assert set(TOOL_SCOPES) == {x.name for x in TOOLS}
    for tool in TOOLS:
        result = required_scopes(
            dict(jsonrpc="2.0", id=1, method="tools/call", params={"name": tool.name})
        )
        assert result == TOOL_SCOPES[tool.name] | {"local-options:connect"}
    for method in (None, [], {}, 1, "unknown"):
        assert required_scopes(dict(jsonrpc="2.0", method=method)) is None
    assert required_scopes([dict(jsonrpc="2.0", id=1, method="tools/list")]) is None
    assert (
        required_scopes(
            dict(jsonrpc="2.0", method="tools/call", params={"name": "local_options_start"})
        )
        is None
    )


def test_side_effect_classes_remain_distinct():
    assert TOOL_SCOPES["local_options_save_plan"] == {"local-options:trade"}
    for name in ("save_draft", "save_preferences", "apply_template", "prepare_plan"):
        assert TOOL_SCOPES["local_options_" + name] == {"local-options:prepare"}
    for name in ("review_plan", "adopt_proposal", "retire_unsent"):
        assert TOOL_SCOPES["local_options_" + name] == {
            "local-options:trade",
            "local-options:account-admin",
        }


def test_delegate_capture_single_state_no_environment_fallback(monkeypatch):
    import ati_shared_sdk.common.license_state as module

    monkeypatch.setattr(
        module,
        "default_cloud_session_token",
        lambda: (_ for _ in ()).throw(AssertionError("environment fallback")),
    )
    state = {
        "install_secret": "fixture-install-secret",
        "install_id": "i",
        "environment_id": "a",
        "cloud_authorization": {"enabled": True, "environment_id": "a"},
    }
    reads = []

    def load():
        reads.append(1)
        return deepcopy(state)

    fake = SimpleNamespace(
        load_state=load,
        _snapshot_from_state=LocalLicenseManager._snapshot_from_state,
        _cloud_context_from_state=LocalLicenseManager._cloud_context_from_state,
    )
    result = LocalLicenseManager.delegated_authorization_context(fake)
    assert len(reads) == 1 and "install_secret" not in result["snapshot"]
    assert not result["context"]["session_token"]


@pytest.mark.parametrize("path", ["/api/auth/mcp/oauth/authorize", "/cloud/auth/oauth/authorize"])
def test_oauth_protocol_query_is_not_audited(path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.audit_middleware import AuditHTTPMiddleware

    app = FastAPI()
    events = []
    app.add_middleware(
        AuditHTTPMiddleware,
        service="fixture",
        reporter=SimpleNamespace(emit_nowait=lambda **event: events.append(event)),
    )

    @app.get(path)
    def response():
        return {"ok": True}

    with TestClient(app) as client:
        assert (
            client.get(
                path, params={"code": "fixture-sensitive-code", "state": "fixture-state"}
            ).status_code
            == 200
        )
    assert events and events[0]["params"]["query"] == {}
    assert "fixture-sensitive-code" not in str(events)


@pytest.mark.parametrize('name', ['algorithm_providers', 'gex_price_result'])
def test_price_provider_reads_require_only_existing_read_scope(name):
    assert required_scopes(dict(jsonrpc='2.0', id=1, method='tools/call',
                                params={'name': 'local_options_' + name})) == {
        'local-options:connect', 'local-options:read'}


def test_gex_price_advice_requires_existing_prepare_not_trade():
    assert required_scopes(dict(jsonrpc='2.0', id=1, method='tools/call',
                                params={'name': 'local_options_gex_price_advice'})) == {
        'local-options:connect', 'local-options:prepare'}


def test_unknown_provider_tool_is_not_inferred_as_read():
    assert required_scopes(dict(jsonrpc='2.0', id=1, method='tools/call',
                                params={'name': 'local_options_unknown_algorithm_providers'})) is None
