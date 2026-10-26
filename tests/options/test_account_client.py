import asyncio
from copy import deepcopy
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot, OptionAccountClient
from ati_shared_sdk.common.options.account_evidence import OptionAccountCapabilities, account_readiness_reasons, reconcile_account
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from tests.options.test_account_evidence import pair  # shared realistic owned-lot fixture


def snapshot(pair):
    observation, ownership = pair
    caps = OptionAccountCapabilities(execution_target=observation.execution_target, approval_status="ALLOWED",
        approval_level="3", permitted_structures=["LONG_CALL"], trading_entitlement="ALLOWED", data_entitlement="ALLOWED",
        lifecycle_support="SUPPORTED", bp_semantics=observation.bp_semantics, snapshot_at=observation.as_of,
        valid_until="2026-10-05T14:01:00Z", source_ref="permissions", readiness_reasons=[])
    evidence = reconcile_account(observation, ownership)
    value = {**evidence.model_dump(mode="json"), "capabilities": caps.model_dump(mode="json"),
        "account_sequence": 1, "recorded_at": observation.received_at}
    rehash(value, evidence.checkpoint)
    return value


def rehash(value, base):
    value["checkpoint"] = digest({"evidence": base, "capabilities": value["capabilities"],
        "account_sequence": value["account_sequence"], "blocking_reasons": value["blocking_reasons"]})


def test_snapshot_roundtrip_and_independent_freshness_bounds(pair):
    value = AccountEvidenceSnapshot.model_validate(snapshot(pair))
    now = utc_datetime(value.recorded_at)
    assert value.require_fresh(now + timedelta(seconds=5)) is value
    with pytest.raises(OptionDomainError, match="ACCOUNT_SNAPSHOT_STALE"):
        value.require_fresh(now + timedelta(seconds=5, microseconds=1))
    with pytest.raises(OptionDomainError, match="TIME_INVALID"):
        value.require_fresh(now - timedelta(microseconds=1))
    with pytest.raises(OptionDomainError, match="TIME_INVALID"):
        value.require_fresh(now.replace(tzinfo=None))
    # The adapter explicitly delegates unknown approval to native order validation.
    # Provider name and account environment do not affect this policy.
    wire = snapshot(pair)
    wire['capabilities'].update(approval_status='UNKNOWN', approval_level=None,
        permitted_structures=[], trading_entitlement='UNKNOWN', lifecycle_support='UNKNOWN',
        readiness_reasons=[], approval_authority='ORDER_VALIDATION', trading_authority='ORDER_VALIDATION',
        advisory_reasons=['OPTION_APPROVAL_UNOBSERVED','LIFECYCLE_SOURCE_UNVERIFIED'])
    rehash(wire, reconcile_account(*pair).checkpoint)
    native = AccountEvidenceSnapshot.model_validate(wire)
    assert native.require_fresh(now).complete
    assert native.capabilities.approval_status == 'UNKNOWN'
    assert native.capabilities.permits_structure('LONG_CALL')
    assert native.capabilities.trading_permission_available
    denied = native.capabilities.model_copy(update=dict(approval_status='DENIED', trading_entitlement='DENIED'))
    assert not denied.permits_structure('LONG_CALL') and not denied.trading_permission_available
    custom = native.capabilities.model_copy(update=dict(execution_target=native.capabilities.execution_target.model_copy(update=dict(broker='provider-v3', environment='LIVE'))))
    assert custom.permits_structure('LONG_CALL') and custom.trading_permission_available
    observed = custom.model_copy(update=dict(approval_authority=None, trading_authority=None))
    assert not observed.permits_structure('LONG_CALL') and not observed.trading_permission_available


@pytest.mark.parametrize('status', ['DENIED', 'UNKNOWN'])
def test_broker_permission_metadata_never_blocks_account_evidence(pair, status):
    wire = snapshot(pair)
    wire['capabilities'].update(approval_status=status, permitted_structures=[], trading_entitlement=status,
        readiness_reasons=['OPTIONS_APPROVAL_'+status, 'TRADING_ENTITLEMENT_'+status, 'ACCOUNT_PERMISSION_DENIED',
            'IB_ACCOUNT_NOT_READY', 'IB_CONNECTION_READ_ONLY'])
    rehash(wire, reconcile_account(*pair).checkpoint)
    result = AccountEvidenceSnapshot.model_validate(wire)
    assert result.complete
    assert result.require_fresh(utc_datetime(result.recorded_at)) is result
    assert result.capabilities.approval_status == status


def test_closed_archive_context_retains_financial_proof_without_reauthorizing_entry(pair):
    wire=snapshot(pair)
    wire['capabilities']['readiness_reasons']=['NEW_ADMISSION_POLICY_REQUIRED']
    base=reconcile_account(*pair).checkpoint
    rehash(wire,base)
    with pytest.raises(ValidationError,match='ACCOUNT_EVIDENCE_INVALID'):
        AccountEvidenceSnapshot.model_validate(wire)
    archive=AccountEvidenceSnapshot.model_validate(wire,context={'closed_archive_financial_evidence':True})
    assert archive.checkpoint==wire['checkpoint'] and archive.model_dump(mode='json')==wire
    # JSON from an archive still fails the normal current-admission decoder.
    with pytest.raises(ValidationError,match='ACCOUNT_EVIDENCE_INVALID'):
        AccountEvidenceSnapshot.model_validate(archive.model_dump(mode='json'))
    changed=deepcopy(wire)
    changed['observation']['positions'][0]['signed_contracts']=1
    changed['observation']['positions'][0]['cost_basis_cash']='240'
    with pytest.raises(ValidationError,match='ACCOUNT_EVIDENCE_INVALID'):
        AccountEvidenceSnapshot.model_validate(changed,context={'closed_archive_financial_evidence':True})


def test_archive_keeps_legacy_quality_notes_without_reclassifying_admission(pair):
    wire=snapshot(pair)
    wire['observation']['quality_reasons']=['LEGACY_COST_UNIT_UNVERIFIED']
    base=digest(dict(broker=wire['observation'],orders=wire['ownership']))
    rehash(wire,base)
    with pytest.raises(ValidationError,match='ACCOUNT_EVIDENCE_INVALID'):
        AccountEvidenceSnapshot.model_validate(wire)
    archived=AccountEvidenceSnapshot.model_validate(wire,context={'closed_archive_financial_evidence':True})
    assert archived.observation.quality_reasons==['LEGACY_COST_UNIT_UNVERIFIED']
    assert archived.checkpoint==wire['checkpoint']
    # Real inventory divergence remains a failure even for financial archives.
    wire['position_diffs'][0]['unallocated_signed_contracts']=1
    with pytest.raises(ValidationError,match='ACCOUNT_EVIDENCE_INVALID'):
        AccountEvidenceSnapshot.model_validate(wire,context={'closed_archive_financial_evidence':True})


@pytest.mark.parametrize("field,changed", [
    ("bp_semantics", "OPTIONS_BUYING_POWER"),
    ("readiness_reasons", ["BROKER_MAINTENANCE"]), ("valid_until", "2026-10-05T13:59:59Z"),
])
def test_correct_digest_cannot_hide_permission_or_freshness_denial(pair, field, changed):
    wire = snapshot(pair)
    wire["capabilities"][field] = changed
    if field == "approval_status": wire["capabilities"]["permitted_structures"] = []
    if field == "valid_until": wire["capabilities"]["snapshot_at"] = "2026-10-05T13:59:00Z"
    rehash(wire, reconcile_account(*pair).checkpoint)
    with pytest.raises(ValidationError, match="ACCOUNT_EVIDENCE_INVALID"):
        AccountEvidenceSnapshot.model_validate(wire)
    caps = OptionAccountCapabilities.model_validate(wire["capabilities"])
    wire["blocking_reasons"] = sorted(account_readiness_reasons(*pair, caps, utc_datetime(wire["recorded_at"])))
    wire["complete"] = False
    rehash(wire, reconcile_account(*pair).checkpoint)
    assert not AccountEvidenceSnapshot.model_validate(wire).complete


@pytest.mark.parametrize("field", ["observation", "ownership", "position"])
def test_old_independent_inputs_cannot_claim_complete_even_with_rehashed_checkpoint(pair, field):
    value = snapshot(pair)
    value["recorded_at"] = "2026-10-05T14:00:06Z"
    # All three clocks remain at 14:00:00, exposing any hidden age-related reasons.
    if field == "observation": value["ownership"]["as_of"] = value["recorded_at"]
    if field == "ownership": value["observation"]["as_of"] = value["observation"]["received_at"] = value["recorded_at"]
    if field == "position":
        value["ownership"]["as_of"] = value["observation"]["as_of"] = value["observation"]["received_at"] = value["recorded_at"]
    from ati_shared_sdk.common.options.account_evidence import BrokerAccountObservation, OrdersOwnershipEvidence
    base = reconcile_account(BrokerAccountObservation.model_validate(value["observation"]), OrdersOwnershipEvidence.model_validate(value["ownership"]))
    rehash(value, base.checkpoint)
    with pytest.raises(ValidationError, match="ACCOUNT_EVIDENCE_INVALID"):
        AccountEvidenceSnapshot.model_validate(value)


def test_account_transport_requests_full_scoped_snapshot_without_implicit_refresh(pair):
    async def scenario():
        body = snapshot(pair)
        target = pair[0].execution_target
        requests = []
        def handle(req):
            requests.append(req)
            assert req.headers["authorization"] == "Bearer " + "a" * 32
            if req.method == "POST":
                assert req.url.path.endswith("/snapshots")
                assert req.read() == canonical_bytes({"context": target.model_dump(mode="json"), "refresh": len(requests)==2,
                    "max_age_ms": 5000, "include_positions": True, "include_open_orders": True})
                return httpx.Response(200, content=canonical_bytes(body))
            assert req.url.params["profile_id"] == target.profile_id
            assert req.url.params["expected_generation"] == str(target.expected_generation)
            return httpx.Response(200, content=canonical_bytes(body["capabilities"]))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://account") as http:
            client = OptionAccountClient("http://account", service_token="a" * 32, client=http)
            assert (await client.snapshot(target)).checkpoint == body["checkpoint"]
            await client.snapshot(target, refresh=True)
            assert (await client.capabilities(target)).execution_target == target
            with pytest.raises(OptionDomainError, match="ACCOUNT_REQUEST_INVALID"):
                await client.snapshot(target, refresh=1)
            assert len(requests) == 3
            await client.aclose()
            assert not http.is_closed
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["other_target", "hash", "extra", "duplicate_json", "redirect", "timeout"])
def test_account_transport_rejects_bad_scope_wire_redirects_and_never_retries(pair, case):
    async def scenario():
        payload = deepcopy(snapshot(pair))
        if case == "other_target":
            payload["capabilities"]["execution_target"]["profile_id"] = "another"
        if case == "hash": payload["checkpoint"] = "0" * 64
        if case == "extra": payload["can_trade"] = True
        calls=[]
        def handle(req):
            calls.append(req)
            if case == "timeout": raise httpx.ReadTimeout("fixture")
            if case == "redirect": return httpx.Response(307, headers={"Location":"http://other/snapshot"},json={})
            return httpx.Response(200, content=b'{"complete":true,"complete":false}' if case == "duplicate_json" else canonical_bytes(payload))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://account", follow_redirects=True) as http:
            client = OptionAccountClient("http://account", service_token="a" * 32, client=http)
            with pytest.raises(OptionDomainError, match="ACCOUNT_EVIDENCE_(RESPONSE_INVALID|TRANSPORT_UNAVAILABLE)"):
                await client.snapshot(pair[0].execution_target)
            assert len(calls)==1
    asyncio.run(scenario())
