"""Official statement upload, separate from strategy and order contracts."""

import base64
import binascii
from datetime import date, datetime
from hashlib import sha256

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel
from .errors import require
from .models import ExecutionTarget
from .canonical import strict_json_loads


async def read_flex_upload(chunks):
    body = bytearray()
    async for chunk in chunks:
        require(len(body) + len(chunk) <= 12 * 1024 * 1024, "FLEX_FILE_INVALID", "Statement upload exceeds the request size limit.")
        body.extend(chunk)
    return FlexStatementImport.model_validate(strict_json_loads(bytes(body)))


class FlexStatementImport(EvidenceModel):
    context: ExecutionTarget
    file_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    xml_base64: str = Field(min_length=4, max_length=11184812)

    def raw_bytes(self):
        try:
            raw = base64.b64decode(self.xml_base64, validate=True)
        except (ValueError, binascii.Error):
            require(False, "FLEX_FILE_INVALID", "Statement must be base64-encoded original XML bytes.")
        require(0 < len(raw) <= 8 * 1024 * 1024 and sha256(raw).hexdigest() == self.file_hash,
                "FLEX_FILE_INVALID", "Statement size or SHA-256 differs from the uploaded file.")
        return raw

    @model_validator(mode="after")
    def validate_file(self):
        require(self.context.broker == "IBKR", "FLEX_BROKER_INVALID", "Flex imports require an IB account.")
        self.raw_bytes()
        return self


class FlexStatementReceipt(EvidenceModel):
    context: ExecutionTarget
    file_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    from_date: str
    to_date: str
    generated_at_local: str
    complete: bool
    event_count: int = Field(ge=0, le=10000)
    unresolved_refs: list[str] = Field(max_length=20000)

    @model_validator(mode="after")
    def validate_coverage(self):
        start, end = date.fromisoformat(self.from_date), date.fromisoformat(self.to_date)
        require(start.isoformat() == self.from_date and end.isoformat() == self.to_date and
                0 <= (end - start).days <= 365,
                "FLEX_COVERAGE_INVALID", "Statement must have a bounded native date range.")
        generated = datetime.fromisoformat(self.generated_at_local)
        require(generated.tzinfo is None and generated.isoformat(timespec="seconds") == self.generated_at_local,
                "FLEX_COVERAGE_INVALID", "Preserve the report's local generation time without inventing a timezone.")
        require(self.complete == (not self.unresolved_refs), "FLEX_COVERAGE_INVALID", "Incomplete statements cannot advance coverage.")
        return self
