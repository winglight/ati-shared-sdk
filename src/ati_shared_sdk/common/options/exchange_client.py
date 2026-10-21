"""Paired Studio bundle/receipt transport; no account commands or trading authority."""

from typing import Literal

import httpx
from pydantic import Field

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import strict_json_loads, utc_datetime
from .errors import require, OptionDomainError
from .models import ImportReceipt
from .exchange import SelectionDelivery


class ExchangeBundleSummary(EvidenceModel):
    bundle_id: Identifier
    instance_id: Identifier
    environment: Literal["PAPER", "LIVE"]
    state: Literal["AVAILABLE"]
    resource_version: int = Field(ge=1)
    payload_hash: Hash
    expires_at: str
    error_code: str | None


class ExchangeBundlePage(EvidenceModel):
    items: list[ExchangeBundleSummary] = Field(max_length=200)
    next_cursor: str | None
    as_of: str
    projection_revision: int = Field(ge=1)


class ExchangeChange(EvidenceModel):
    schema_: Literal['option.exchange-event/v1'] = Field(alias='schema')
    type: Literal['exchange.resync', 'exchange.changed', 'exchange.closed']
    cursor: str = Field(min_length=1, max_length=4096, pattern=r'^[\x21-\x7e]+$')
    instance_id: Identifier
    environment: Literal['PAPER', 'LIVE']
    reason: str = Field(min_length=1, max_length=128)
    as_of: str
    code: str | None = Field(default=None, max_length=128)


class ImportReceiptAck(EvidenceModel):
    receipt_id: Identifier
    revision: int = Field(ge=1)
    content_hash: Hash
    status: Literal["ACCEPTED", "DUPLICATE"]

    def check(self, receipt):
        require((self.receipt_id, self.revision, self.content_hash) ==
                (receipt.receipt_id, receipt.revision, receipt.content_hash),
                "EXCHANGE_ACK_MISMATCH", "Peer acknowledged another receipt/revision/hash.")
        return self


class OptionExchangeClient:
    def __init__(self, base_url, *, pairing_token, client=None):
        require(bool(base_url) and bool(pairing_token), "EXCHANGE_DELIVERY_UNCONFIGURED", "Paired Studio endpoint and credential are required.")
        self.base_url, self.pairing_token = base_url.rstrip("/"), pairing_token
        self.client = client or httpx.AsyncClient(timeout=10, follow_redirects=False)
        self.owns_client = client is None

    async def exchange_events(self, *, cursor=None, instance_id, environment):
        """Block for paired invalidations; every connection starts with resync.

        Notifications grant no authority. Callers replay the normal durable
        catalog/receipt protocols, and retain the opaque signed cursor exactly.
        Idle streams have no read timeout or scheduled refresh request.
        """
        require(cursor is None or type(cursor) is str and 0 < len(cursor) <= 4096 and all(33 <= ord(c) <= 126 for c in cursor),
                'EXCHANGE_CURSOR_INVALID', 'Use the original bounded exchange event cursor.')
        headers = {'Authorization': 'Bearer '+self.pairing_token, 'Accept': 'text/event-stream'}
        if cursor:
            headers['Last-Event-ID'] = cursor
        async with self.client.stream('GET', self.base_url+'/strategy-studio/options/v1/exchange/events',
                headers=headers, timeout=httpx.Timeout(10, read=None), follow_redirects=False) as response:
            if response.status_code in {401, 403}:
                raise OptionDomainError('EXCHANGE_PAIRING_REQUIRED', 'Paired exchange authorization was withdrawn.', status=response.status_code)
            if 400 <= response.status_code < 500 and response.status_code != 429:
                raise OptionDomainError('EXCHANGE_EVENTS_REQUEST_INVALID', 'Exchange rejected the scoped notification request.', status=response.status_code)
            if response.status_code in {502,503,504}:
                # The upstream stream was unavailable during a real restart.
                # Retain the public domain code while identifying the transport
                # cause for the caller's existing reconnect policy.
                raise OptionDomainError('EXCHANGE_EVENTS_UNAVAILABLE', 'Paired exchange notification transport is unavailable.', status=503) from httpx.ConnectError(
                    'Paired notification upstream unavailable.',request=response.request)
            if response.status_code != 200:
                raise OptionDomainError('EXCHANGE_EVENTS_UNAVAILABLE', 'Paired exchange notification transport is unavailable.', status=503)
            require(response.headers.get('content-type', '').split(';')[0] == 'text/event-stream',
                    'EXCHANGE_EVENT_INVALID', 'Expected paired exchange event stream.')
            event, identity, data, size = None, None, [], 0
            async for line in response.aiter_lines():
                size += len(line)
                require(size <= 65536, 'EXCHANGE_EVENT_INVALID', 'Exchange event exceeds its bounded envelope.')
                if not line:
                    if data:
                        try:
                            change = ExchangeChange.model_validate(strict_json_loads('\n'.join(data)))
                        except (ValueError, TypeError) as exc:
                            raise OptionDomainError('EXCHANGE_EVENT_INVALID', 'Malformed paired exchange event.') from exc
                        require(change.type == event and change.cursor == identity,
                                'EXCHANGE_EVENT_INVALID', 'Exchange event type or cursor differs from its envelope.')
                        require((change.instance_id, change.environment) == (instance_id, environment),
                                'EXCHANGE_AUDIENCE_MISMATCH', 'Exchange event belongs to another installation.')
                        utc_datetime(change.as_of)
                        yield change
                    event, identity, data, size = None, None, [], 0
                elif not line.startswith(':'):
                    name, _, value = line.partition(':')
                    if value.startswith(' '):
                        value = value[1:]
                    if name == 'event':
                        event = value
                    elif name == 'id':
                        identity = value
                    elif name == 'data':
                        data.append(value)

    async def list_bundles(self, *, cursor=None, limit=50):
        require(type(limit) is int and 1 <= limit <= 200, "EXCHANGE_PAGE_INVALID", "Use a bounded bundle page.")
        params = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        response = await self.client.get(self.base_url + "/strategy-studio/options/v1/exchange/bundles",
            headers={"Authorization": "Bearer " + self.pairing_token}, params=params, follow_redirects=False)
        require(response.status_code == 200 and len(response.content) <= 1024 * 1024,
            "EXCHANGE_DELIVERY_UNAVAILABLE", "Paired Studio bundle page is unavailable.")
        page = ExchangeBundlePage.model_validate(strict_json_loads(response.content))
        require(len(page.items) <= limit and len({item.bundle_id for item in page.items}) == len(page.items),
            "EXCHANGE_PAGE_INVALID", "Bundle page contains duplicates or exceeds its requested limit.")
        utc_datetime(page.as_of)
        for item in page.items:
            utc_datetime(item.expires_at)
        return page

    async def download_bundle(self, bundle_id):
        require(type(bundle_id) is str and bool(bundle_id) and all(char.isascii() and (char.isalnum() or char in "_-") for char in bundle_id),
            "EXCHANGE_BUNDLE_INVALID", "A bundle path requires an opaque identifier.")
        response = await self.client.get(self.base_url + "/strategy-studio/options/v1/exchange/bundles/" + bundle_id,
            headers={"Authorization": "Bearer " + self.pairing_token}, follow_redirects=False)
        require(response.status_code == 200 and len(response.content) <= 1024 * 1024,
            "EXCHANGE_DELIVERY_UNAVAILABLE", "Paired Studio bundle download is unavailable.")
        return SelectionDelivery.model_validate(strict_json_loads(response.content))

    async def deliver_receipt(self, receipt):
        receipt = ImportReceipt.model_validate(receipt.model_dump(mode="json", by_alias=True))
        response = await self.client.post(self.base_url + "/strategy-studio/options/v1/exchange/receipts",
            headers={"Authorization": "Bearer " + self.pairing_token, "Idempotency-Key": receipt.receipt_id},
            json=receipt.model_dump(mode="json", by_alias=True), follow_redirects=False)
        require(response.status_code in {200, 201}, "EXCHANGE_DELIVERY_UNAVAILABLE", "Paired Studio has not acknowledged the receipt.")
        require(len(response.content) <= 1024 * 1024, "EXCHANGE_ACK_INVALID", "Peer ACK is too large.")
        return ImportReceiptAck.model_validate(strict_json_loads(response.content)).check(receipt)

    async def research_consent(self, consent):
        from .canonical import digest
        from .research_exchange import ResearchConsent, ResearchConsentAck
        consent = ResearchConsent.model_validate(consent.model_dump(mode="json"))
        body = consent.model_dump(mode="json")
        response = await self.client.post(self.base_url + "/strategy-studio/options/v1/exchange/consent",
            headers={"Authorization": "Bearer " + self.pairing_token, "Idempotency-Key": "consent_" + digest(body)},
            json=body, follow_redirects=False)
        require(response.status_code == 200 and len(response.content) <= 1024 * 1024,
            "EXCHANGE_DELIVERY_UNAVAILABLE", "Peer has not acknowledged research consent.")
        ack = ResearchConsentAck.model_validate(strict_json_loads(response.content))
        require((ack.instance_id, ack.environment, ack.revision, ack.content_hash) ==
                (consent.instance_id, consent.environment, consent.revision, digest(body)),
                "RESEARCH_ACK_MISMATCH", "Peer acknowledged another consent version/hash.")
        return ack

    async def deliver_research(self, batch):
        from .research_exchange import ResearchBatch, ResearchBatchAck
        batch = ResearchBatch.model_validate(batch.model_dump(mode="json", by_alias=True))
        response = await self.client.post(self.base_url + "/strategy-studio/options/v1/exchange/execution-samples",
            headers={"Authorization": "Bearer " + self.pairing_token, "Idempotency-Key": batch.batch_id},
            json=batch.model_dump(mode="json", by_alias=True), follow_redirects=False)
        require(response.status_code == 200 and len(response.content) <= 1024 * 1024,
            "EXCHANGE_DELIVERY_UNAVAILABLE", "Peer has not acknowledged research samples.")
        return ResearchBatchAck.model_validate(strict_json_loads(response.content)).check(batch)

    async def aclose(self):
        if self.owns_client:
            await self.client.aclose()
