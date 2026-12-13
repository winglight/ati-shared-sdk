"""Read-only delivery contract for broker results already received by Runner."""

import json
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RetainedTradeCallback(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sequence: int = Field(ge=1)
    json_payload: str = Field(min_length=2)
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_wire(self):
        if sha256(self.json_payload.encode()).hexdigest() != self.payload_hash:
            raise ValueError("Retained callback payload differs from its hash")
        payload = self.payload()
        if not isinstance(payload.get("adapter_id"), str) or not payload["adapter_id"]:
            raise ValueError("Retained callback lacks its original adapter identity")
        return self

    def payload(self) -> dict:
        payload = json.loads(self.json_payload)
        if not isinstance(payload, dict):
            raise ValueError("Retained callback must be a JSON object")
        return payload


class TradeCallbackPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    after: int = Field(ge=0)
    items: list[RetainedTradeCallback] = Field(max_length=100)

    @model_validator(mode="after")
    def contiguous(self):
        if any(item.sequence != self.after + index for index, item in enumerate(self.items, start=1)):
            raise ValueError("Retained callback page skipped or replayed a sequence")
        return self
