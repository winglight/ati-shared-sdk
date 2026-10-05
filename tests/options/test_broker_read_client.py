import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest

from algo_trader_broker_sdk import dataclass_to_payload as payload
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.options import (
    ActivityQuery, BrokerOptionBinding, ContractPage, OptionActivityPage, OptionBar,
    OptionCapabilities, OptionCapability, OptionConnectionContext, OptionContextRequest,
    OptionContract, OptionContractKey, OptionContractQuery, OptionHistoryPage, OptionHistoryRequest,
    OptionMarketSnapshot, OptionQuote, OptionReconciliation, OptionScope, QualificationBatch,
    QualificationRequest, QualificationResult, ReconcileOptionsRequest, SnapshotRequest,
    NativeBuyingPower, OptionAccountPermissions, OptionAccountState,
)
from ati_shared_sdk.common.broker.options_validation import validate_read_response
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError

TIME = "2026-10-05T14:00:00Z"
SCOPE = OptionScope("options/1.0", digest(["ALPACA", "PAPER", "stable-a"]), "profile", 7, "stable-a", "paper")
SELECT = OptionContextRequest("options/1.0", "ALPACA", "paper", "profile", "legacy-a", 3)
CONTEXT = OptionConnectionContext(SCOPE, "ALPACA", "legacy-a", 3, "a" * 64, TIME)
KEY = OptionContractKey("SPY", "2026-10-09", "C", "600", "USD", 100, "AMERICAN", "PHYSICAL", "STANDARD_100_SHARES")
CONTRACT = OptionContract("opt_" + digest(payload(KEY)), KEY, None, None, None, "ACTIVE")
BINDING = BrokerOptionBinding("alpaca_paper", "fixture", "paper", SCOPE.account, CONTRACT.canonical_id,
    "vendor-1", "SPY261009C00600000", None, TIME, "catalog-1")
SNAPSHOT = SnapshotRequest(**payload(SCOPE), bindings=(BINDING,), feed="OPRA", purpose="RESEARCH", max_age_ms=3000, max_leg_skew_ms=1000)
HISTORY = OptionHistoryRequest(**{**{field: getattr(SNAPSHOT, field) for field in SNAPSHOT.__dataclass_fields__},
    "data_kind": "BAR", "time_from": TIME, "time_to": "2026-10-05T14:01:00Z", "adjustment": "raw", "cursor": None, "limit": 10})
QUERY = OptionContractQuery(**payload(SCOPE), underlying="SPY", expiry_from="2026-10-09", expiry_to="2026-10-09",
    right="C", strike_min="599", strike_max="601", cursor=None, limit=1)
QUALIFY = QualificationRequest(**payload(SCOPE), contracts=(CONTRACT,))
RECONCILE = ReconcileOptionsRequest(**payload(SCOPE), since=None, cursor=None)
ACTIVITY = ActivityQuery(**payload(RECONCILE), limit=20)
CAP = OptionCapability("UNKNOWN", ("FIXTURE_ONLY",), ())
CAPABILITIES = OptionCapabilities(SCOPE, "alpaca_paper", "fixture", "rev-1", TIME, "2026-10-05T14:00:05Z",
    CAP, CAP, CAP, CAP, CAP, CAP, CAP, CAP, CAP, CAP, CAP, ("OPRA",), ())


@asynccontextmanager
async def client(handler, token="m" * 32):
    instance = BrokerRunnerClient(object(), options_service_token=token)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fixture") as transport:
        async def connected(): return transport
        instance._ensure_client = connected
        yield instance


@pytest.mark.parametrize("method,path,query,result", [
    ("establish_option_context", "/context", SELECT, CONTEXT),
    ("guard_option_context", "/guard", SCOPE, None),
    ("option_capabilities", "/capabilities", SCOPE, CAPABILITIES),
    ("option_account_permissions", "/account/permissions", SCOPE, OptionAccountPermissions(SCOPE, "UNKNOWN", None, (),
        "UNKNOWN", "UNKNOWN", "UNSUPPORTED", "UNKNOWN", TIME, "2026-10-05T14:00:05Z", "fixture", ())),
    ("option_account_state", "/account/state", SCOPE, OptionAccountState(SCOPE, "snapshot", TIME, TIME, "USD", "1", "1", None,
        (NativeBuyingPower("fixture_native", "1"),), "UNKNOWN", "checkpoint", (), (), (), (), False, False, False, False, ())),
    ("list_option_contracts", "/contracts/query", QUERY, ContractPage((CONTRACT,), None, True, TIME)),
    ("qualify_option_contracts", "/contracts/qualify", QUALIFY, QualificationBatch((QualificationResult(CONTRACT.canonical_id, "EXACT", BINDING, CONTRACT, ()),), TIME)),
    ("option_snapshot", "/snapshots", SNAPSHOT, OptionMarketSnapshot("snap", (), (CONTRACT.canonical_id,), False, 0, TIME)),
    ("option_history", "/history", HISTORY, OptionHistoryPage("BAR", (), (), (), None, True, "UNAVAILABLE", "fixture", TIME)),
    ("reconcile_options", "/reconciliation", RECONCILE, OptionReconciliation((), (), (), (), True, True, True, False, (), None, TIME)),
    ("option_lifecycle_events", "/lifecycle/query", ACTIVITY, OptionActivityPage((), None, True, TIME)),
])
def test_every_read_uses_strict_scoped_transport_without_legacy_calls(method, path, query, result):
    calls = []
    def handle(http):
        calls.append(http.url.path)
        assert http.headers["authorization"] == "Bearer " + "m" * 32
        assert strict_json_loads(http.content) == payload(query)
        return httpx.Response(200, json=payload(result) if result is not None else {"scope": payload(query), "verified": True})
    async def run():
        async with client(handle) as remote:
            assert await getattr(remote, method)(query) == result
    asyncio.run(run())
    assert calls == ["/broker/options/v1" + path]


@pytest.mark.parametrize("body", [b'{"scope":{},"verified":true,"verified":true}', b'{"scope":1.0}', b'<html>upstream failure</html>'])
def test_client_rejects_duplicate_keys_floats_and_non_json(body):
    async def run():
        async with client(lambda _: httpx.Response(200, content=body)) as remote:
            with pytest.raises(OptionDomainError) as error:
                await remote.guard_option_context(SCOPE)
            assert error.value.status == 502
    asyncio.run(run())


def test_client_preserves_domain_rejection_and_never_retries_transport_failure():
    calls = []
    async def run():
        async with client(lambda _: httpx.Response(409, json=OptionDomainError("CONNECTION_FENCED", "Old connection").response("c"))) as remote:
            with pytest.raises(OptionDomainError) as error:
                await remote.guard_option_context(SCOPE)
            assert (error.value.code, error.value.status) == ("CONNECTION_FENCED", 409)
        def unavailable(query):
            calls.append(query)
            raise httpx.ReadTimeout("fixture timeout")
        async with client(unavailable) as remote:
            with pytest.raises(OptionDomainError, match="TRANSPORT_UNAVAILABLE"):
                await remote.guard_option_context(SCOPE)
    asyncio.run(run())
    assert len(calls) == 1


def test_missing_credentials_and_untyped_requests_cannot_make_a_network_call():
    def forbidden(_): raise AssertionError("Unexpected HTTP call")
    async def run():
        async with client(forbidden, token=None) as remote:
            with pytest.raises(OptionDomainError, match="SERVICE_AUTH_UNCONFIGURED"):
                await remote.guard_option_context(SCOPE)
        async with client(forbidden) as remote:
            with pytest.raises(OptionDomainError, match="OPTIONS_CONTRACT_INVALID"):
                await remote.guard_option_context(payload(SCOPE))
    asyncio.run(run())


@pytest.mark.parametrize("query,result", [
    (SELECT, replace(CONTEXT, profile_revision=4)),
    (SELECT, replace(CONTEXT, scope=replace(SCOPE, execution_target="f" * 64))),
    (SCOPE, replace(CAPABILITIES, scope=replace(SCOPE, expected_generation=8))),
    (QUERY, ContractPage((replace(CONTRACT, canonical_id="opt_" + "f" * 64),), None, True, TIME)),
    (replace(QUERY, right="P"), ContractPage((CONTRACT,), None, True, TIME)),
    (QUALIFY, QualificationBatch((), TIME)),
    (SNAPSHOT, OptionMarketSnapshot("snap", (), (), True, 0, TIME)),
    (SNAPSHOT, OptionMarketSnapshot("snap", (), (CONTRACT.canonical_id, CONTRACT.canonical_id), False, 0, TIME)),
    (HISTORY, OptionHistoryPage("QUOTE", (), (), (), None, True, "COMPLETE", "fixture", TIME)),
    (HISTORY, OptionHistoryPage("BAR", (OptionBar(CONTRACT.canonical_id, "2026-10-05T14:01:00Z", "1", "1", "1", "1", 1),), (), (), None, True, "COMPLETE", "fixture", TIME)),
])
def test_mismatched_or_incomplete_response_is_never_accepted(query, result):
    with pytest.raises(OptionDomainError) as error:
        validate_read_response(query, result)
    assert error.value.status == 502


def test_requested_feed_and_economic_identity_cannot_be_substituted():
    quote = OptionQuote(CONTRACT.canonical_id, "1", "2", 1, 1, TIME, TIME, "fixture", "INDICATIVE", "RESEARCH_ONLY", "fixture",
        None, None, None, None, None, None, None, None, None)
    with pytest.raises(OptionDomainError, match="feed"):
        validate_read_response(SNAPSHOT, OptionMarketSnapshot("snap", (quote,), (), True, 0, TIME))
    other_key = replace(KEY, strike="601")
    other = replace(CONTRACT, key=other_key, canonical_id="opt_" + digest(payload(other_key)))
    substitution = QualificationBatch((QualificationResult(CONTRACT.canonical_id, "UNSUPPORTED", None, other, ("UNSUPPORTED",)),), TIME)
    with pytest.raises(OptionDomainError, match="economic"):
        validate_read_response(QUALIFY, substitution)
