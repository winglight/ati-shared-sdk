import asyncio
from base64 import b64encode
from hashlib import sha256

import httpx
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.broker_journal import JournalPage, JournalQuery, SourceWatermark, journal_event_id
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget

TARGET = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="account", profile_id="profile", expected_generation=1)
TIME = "2026-10-05T14:00:00Z"


def page():
    event = dict(sequence=1, created_at=TIME, kind="RAW", raw=dict(receipt_id="br_test", source="fixture", native_event_id=None,
        observed_target=TARGET.model_dump(mode="json"), raw_payload_base64=b64encode(b'{"price":1.123456789012}').decode(),
        raw_hash=sha256(b'{"price":1.123456789012}').hexdigest()))
    event["event_id"] = journal_event_id(TARGET, event)
    return dict(context=TARGET.model_dump(mode="json"), after_sequence=0, next_sequence=1, head_sequence=2, has_more=True, events=[event])


@pytest.mark.parametrize("case", ["gap", "huge-gap", "missing", "hash", "raw", "other-account", "extra", "float", "watermark"])
def test_journal_contract_rejects_missing_changed_or_cross_account_evidence(case):
    value = page()
    if case == "gap": value["events"][0]["sequence"] = 2
    if case == "huge-gap": value.update(next_sequence=2**53 - 1, head_sequence=2**53 - 1)
    if case == "missing": value["events"] = []
    if case == "hash": value["events"][0]["event_id"] = "0" * 64
    if case == "raw": value["events"][0]["raw"]["raw_payload_base64"] = "invalid!"
    if case == "other-account": value["events"][0]["raw"]["observed_target"]["account_id"] = "other"
    if case == "extra": value["complete"] = True
    if case == "float": value["next_sequence"] = 1.0
    if case == "watermark":
        value["events"] = [dict(kind="WATERMARK", sequence=1, created_at=TIME, event_id="0" * 64, captured_through_sequence=2,
            watermark=dict(source="fixture", dataset="EXECUTIONS", source_ref="run", query_hash="a" * 64,
                range_start=TIME, range_end=TIME, cursor="next-page", source_complete=True, unresolved_refs=[], reconciled_at=TIME))]
    with pytest.raises((ValidationError, OptionDomainError)):
        JournalPage.model_validate(value)


def test_reconnect_can_deliver_old_connection_raw_facts_without_changing_stable_identity():
    value = page()
    value["context"].update(profile_id="new", expected_generation=9)
    assert JournalPage.model_validate(value).events[0].raw.observed_target.expected_generation == 1


@pytest.mark.parametrize("case", ["good", "scope", "cursor", "unexpected-status", "transport", "no-auth"])
def test_typed_client_validates_journal_scope_and_does_not_retry(case):
    async def scenario():
        calls = []
        body = page()
        if case == "scope": body["context"]["profile_id"] = "other"
        if case == "cursor": body.update(after_sequence=1, next_sequence=1, head_sequence=1, has_more=False, events=[])
        def handle(request):
            calls.append(request)
            assert request.headers["authorization"] == "Bearer " + "d" * 32
            if case == "transport": raise httpx.ReadTimeout("fixture lost journal response")
            return httpx.Response(202 if case == "unexpected-status" else 200, content=canonical_bytes(body))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://runner") as http:
            client = BrokerRunnerClient(object(), options_service_token=None if case == "no-auth" else "d" * 32)
            async def connected(): return http
            client._ensure_client = connected
            request = JournalQuery(context=TARGET, after_sequence=0, limit=1)
            if case == "good": assert (await client.option_journal_events(request)).next_sequence == 1
            else:
                with pytest.raises(OptionDomainError): await client.option_journal_events(request)
            assert len(calls) == (0 if case == "no-auth" else 1)
    asyncio.run(scenario())


def test_source_complete_is_range_specific_and_cannot_hide_missing_pages_or_unresolved_refs():
    evidence = dict(source="fixture", dataset="LIFECYCLE", source_ref="run", query_hash="a" * 64, range_start=TIME,
        range_end=TIME, cursor=None, source_complete=True, unresolved_refs=[], reconciled_at=TIME)
    assert SourceWatermark(**evidence).source_complete
    for change in ({"cursor": "next"}, {"unresolved_refs": ["missing-report"]}, {"range_start": "2026-10-06T00:00:00Z"}):
        with pytest.raises((ValidationError, OptionDomainError)):
            SourceWatermark(**{**evidence, **change})
