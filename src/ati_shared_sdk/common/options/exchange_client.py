"""Paired Studio receipt transport; never publishes account/trading evidence."""

from typing import Literal

import httpx
from pydantic import Field

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import strict_json_loads
from .errors import require
from .models import ImportReceipt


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

    async def deliver_receipt(self, receipt):
        receipt = ImportReceipt.model_validate(receipt.model_dump(mode="json", by_alias=True))
        response = await self.client.post(self.base_url + "/strategy-studio/options/v1/exchange/receipts",
            headers={"Authorization": "Bearer " + self.pairing_token, "Idempotency-Key": receipt.receipt_id},
            json=receipt.model_dump(mode="json", by_alias=True), follow_redirects=False)
        require(response.status_code in {200, 201}, "EXCHANGE_DELIVERY_UNAVAILABLE", "Paired Studio has not acknowledged the receipt.")
        require(len(response.content) <= 1024 * 1024, "EXCHANGE_ACK_INVALID", "Peer ACK is too large.")
        return ImportReceiptAck.model_validate(strict_json_loads(response.content)).check(receipt)

    async def aclose(self):
        if self.owns_client:
            await self.client.aclose()
