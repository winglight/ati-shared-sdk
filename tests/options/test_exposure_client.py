import asyncio
from copy import deepcopy

import httpx
import pytest

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exposure import ExposureCommit, ExposureRelease, ExposureReserve
from ati_shared_sdk.common.options.exposure_client import ExposureClient


def request():
    return ExposureReserve.model_validate(dict(claim=dict(
        execution_target=dict(account_id="paper", broker="ALPACA", environment="PAPER", profile_id="profile", expected_generation=1),
        owner_domain="LEGACY", owner_id="strategy", command_id="reserve-1", opening_or_reducing="OPENING",
        required_cash="12.000000000001", required_buying_power="12.000000000001", incremental_max_loss_cash="12.000000000001",
        contract_deltas=[dict(instrument_id="SPY", asset_class="US_EQUITY", signed_quantity="1")],
        estimation_source="certified-stock", estimation_as_of="2026-10-05T14:00:00Z", broker_snapshot_id="broker-1",
        expires_at="2026-10-05T14:00:30Z"), account_checkpoint="a" * 64, order_payload_hash="b" * 64))


def receipt(req):
    return dict(reservation_id="reservation", execution_target=req.claim.execution_target.model_dump(mode="json"),
        owner_domain="LEGACY", owner_id=req.claim.owner_id, command_id=req.claim.command_id,
        claim_hash=digest(req.claim.model_dump(mode="json")), status="HELD", held_bp_cash=req.claim.required_buying_power,
        held_risk_cash=req.claim.incremental_max_loss_cash, remaining_bp_cash=req.claim.required_buying_power,
        bound_order_group_id=None, bound_legacy_order_id=None, account_checkpoint=req.account_checkpoint,
        created_at="2026-10-05T14:00:00Z", expires_at="2026-10-05T14:00:30Z", resource_version=1)


def test_transport_full_context_exact_decimal_original_receipts_and_injected_client_ownership():
    async def scenario():
        req = request()
        target = req.claim.execution_target
        result = receipt(req)
        calls = []
        def handle(http_req):
            calls.append(http_req)
            assert http_req.headers["authorization"] == "Bearer " + "o" * 32
            if http_req.method == "GET":
                assert http_req.url.params["account_id"] == target.account_id
                assert http_req.url.params["expected_generation"] == "1"
                assert len(http_req.url.params["execution_target"]) == 64
            return httpx.Response(200, content=canonical_bytes(result))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://risk") as http:
            client = ExposureClient("http://risk", service_token="o" * 32, client=http)
            assert (await client.reserve(req)).held_bp_cash == "12.000000000001"
            assert calls[-1].content == canonical_bytes(req.model_dump(mode="json"))
            result.update(status="COMMITTED", bound_legacy_order_id="order", expires_at=None, resource_version=2)
            claimed = await client.claim("reservation", ExposureCommit(context=target, command_id="claim", order_id="order",
                order_payload_hash=req.order_payload_hash, expected_version=1))
            assert claimed.bound_legacy_order_id == "order"
            assert calls[-1].url.path.endswith("/reservation/claim")
            assert (await client.get("reservation", target)).status == "COMMITTED"
            result.update(status="RELEASED", remaining_bp_cash="0", resource_version=3)
            assert (await client.release("reservation", ExposureRelease(context=target, command_id="release", expected_version=2,
                reason="cancelled", orders_evidence_ref="terminal-proof"))).status == "RELEASED"
            await client.aclose()
            assert not http.is_closed
    asyncio.run(scenario())


@pytest.mark.parametrize("field,value", [
    ("claim_hash", "f" * 64), ("command_id", "another"), ("owner_domain", "MANUAL"), ("owner_id", "another"),
    ("held_bp_cash", "12"), ("remaining_bp_cash", "0"), ("held_risk_cash", "0"), ("account_checkpoint", "f" * 64),
    ("status", "COMMITTED"), ("bound_legacy_order_id", "order"), ("resource_version", 2), ("expires_at", None),
    ("expires_at", "2026-10-05T14:00:31Z"), ("expires_at", "2026-10-05T14:00:00Z"),
    ("extra_authority", True), ("execution_target", {"account_id": "other"}),
])
def test_reserve_rejects_mismatched_receipt(field, value):
    async def scenario():
        req = request()
        result = deepcopy(receipt(req))
        result[field] = value
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=canonical_bytes(result))), base_url="http://risk") as http:
            with pytest.raises(OptionDomainError, match="EXPOSURE_RESPONSE_INVALID"):
                await ExposureClient("http://risk", service_token="o" * 32, client=http).reserve(req)
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["get_other_id", "claim_other_order", "claim_held", "release_committed", "duplicate", "redirect", "timeout", "conflict"])
def test_status_identity_transport_errors_and_no_write_retries(case):
    async def scenario():
        req = request()
        target = req.claim.execution_target
        result = receipt(req)
        calls = []
        def handle(http_req):
            calls.append(http_req)
            if case == "timeout": raise httpx.ReadTimeout("fixture")
            if case == "redirect": return httpx.Response(307, headers={"Location": "http://untrusted/"}, json={})
            if case == "conflict": return httpx.Response(409, json={"error": {"code": "IDEMPOTENCY_CONFLICT", "message": "Conflict"}})
            if case == "duplicate": return httpx.Response(200, content=b'{"status":"HELD","status":"RELEASED"}')
            return httpx.Response(200, content=canonical_bytes(result))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://risk", follow_redirects=True) as http:
            client = ExposureClient("http://risk", service_token="o" * 32, client=http)
            with pytest.raises(OptionDomainError) as caught:
                if case == "get_other_id": await client.get("different", target)
                elif case.startswith("claim"):
                    if case == "claim_other_order": result.update(status="COMMITTED", bound_legacy_order_id="alien", expires_at=None)
                    await client.claim("reservation", ExposureCommit(context=target, command_id="claim", order_id="order", order_payload_hash="b"*64, expected_version=1))
                elif case == "release_committed":
                    result.update(status="COMMITTED")
                    await client.release("reservation", ExposureRelease(context=target, command_id="release", expected_version=1, reason="cancel", orders_evidence_ref=None))
                else: await client.reserve(req)
            expected = "EXPOSURE_TRANSPORT_UNAVAILABLE" if case == "timeout" else "IDEMPOTENCY_CONFLICT" if case == "conflict" else "EXPOSURE_RESPONSE_INVALID"
            assert caught.value.code == expected and len(calls) == 1
    asyncio.run(scenario())


def test_reconnect_does_not_hide_or_relabel_a_retained_financial_reservation():
    req=request()
    original=receipt(req)
    current=req.claim.execution_target.model_copy(update={'profile_id':'reconnected','expected_generation':91})
    result=ExposureClient._checked(original,current,'reservation')
    assert result.execution_target==req.claim.execution_target
    assert result.claim_hash==original['claim_hash']
    for changes in ({'account_id':'foreign'},{'environment':'LIVE'},{'broker':'foreign-provider'}):
        with pytest.raises(OptionDomainError):
            ExposureClient._checked(original,current.model_copy(update=changes),'reservation')


@pytest.mark.parametrize(("owner", "status", "remaining", "valid"), [
    ("LEGACY", "REFLECTED", "12.000000000001", True),
    ("MANUAL", "REFLECTED", "12.000000000001", True),
    ("LEGACY", "REFLECTED", "0", True),
    ("LEGACY", "REFLECTED", "1", False),
    ("OPTIONS", "REFLECTED", "12.000000000001", False),
    ("OPTIONS", "REFLECTED", "0", True),
    ("LEGACY", "RELEASED", "12.000000000001", False),
    ("MANUAL", "EXPIRED", "12.000000000001", False),
])
def test_callback_settlement_preserves_cash_hold_without_weakening_terminal_checks(owner, status, remaining, valid):
    command = request()
    retained = receipt(command) | dict(owner_domain=owner, status=status, remaining_bp_cash=remaining,
        bound_order_group_id="order" if owner == "OPTIONS" else None,
        bound_legacy_order_id=None if owner == "OPTIONS" else "order", expires_at=None, resource_version=3)
    if valid:
        result = ExposureClient._checked(retained, command.claim.execution_target)
        assert result.remaining_bp_cash == remaining
    else:
        with pytest.raises(OptionDomainError, match="EXPOSURE_RECEIPT_CONFLICT"):
            ExposureClient._checked(retained, command.claim.execution_target)
