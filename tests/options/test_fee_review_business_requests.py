"""Fee operations carry economic IDs, not caller-selected execution connections."""

import asyncio

import httpx
import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.fee_allocation import (
    FeeAllocationRequest,
    PendingFeeQuery,
)
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient


def command():
    return FeeAllocationRequest(
        basket_id="basket",
        command_id="command",
        fee_key="a" * 64,
        fee_hash="b" * 64,
        fill_id="fill",
        expected_fee_revision=0,
        reviewed_by="owner",
        reason="Reviewed original statement",
    )


def test_requests_have_no_connection_fields_and_ignore_legacy_metadata():
    for model, wire in [
        (PendingFeeQuery, dict(basket_id="basket", after_cursor=0, limit=20)),
        (FeeAllocationRequest, command().model_dump(mode="json")),
    ]:
        value = model.model_validate(
            {**wire, "context": {"account_id": "not-an-execution-target"}}
        )
        assert "context" not in value.model_dump(mode="json")
        assert "context" not in model.model_json_schema()["properties"]
        assert not {
            "broker",
            "account_id",
            "environment",
            "profile_id",
            "expected_generation",
        } & set(model.model_json_schema()["properties"])


def test_fill_id_is_part_of_page_response_identity():
    async def run():
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "query": dict(
                        basket_id="basket",
                        fill_id="wrong-fill",
                        after_cursor=0,
                        limit=20,
                    ),
                    "fees": [],
                    "next_cursor": 0,
                    "has_more": False,
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://orders"
        ) as http:
            client = OptionOrdersClient(
                "http://orders", service_token="o" * 32, client=http
            )
            with pytest.raises(OptionDomainError) as error:
                await client.pending_fees(
                    PendingFeeQuery(
                        basket_id="basket", fill_id="fill", after_cursor=0, limit=20
                    )
                )
            assert error.value.code == "FEE_ALLOCATION_RESPONSE_INVALID"

    asyncio.run(run())


def test_unknown_write_response_is_not_automatically_retried():
    async def run():
        calls = []

        def handler(request):
            calls.append(request)
            raise httpx.ReadTimeout("response lost", request=request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://orders"
        ) as http:
            client = OptionOrdersClient(
                "http://orders", service_token="o" * 32, client=http
            )
            with pytest.raises(OptionDomainError):
                await client.allocate_fee(command())
        assert len(calls) == 1
        assert b"context" not in calls[0].content

    asyncio.run(run())
