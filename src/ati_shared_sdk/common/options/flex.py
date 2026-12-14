"""Evidence and bounded coverage for retained broker statements."""

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel
from .errors import require
from .models import ExecutionTarget
from .canonical import digest, utc_datetime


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


class FlexCoverageQuery(EvidenceModel):
    context: ExecutionTarget
    from_date: str
    to_date: str

    @model_validator(mode="after")
    def bounded(self):
        start, end = date.fromisoformat(self.from_date), date.fromisoformat(self.to_date)
        require(start.isoformat() == self.from_date and
                end.isoformat() == self.to_date and 0 <= (end - start).days <= 365,
                "FLEX_COVERAGE_INVALID", "Use a scoped account and at most 366 native report dates.")
        return self


class FlexCoveredDay(EvidenceModel):
    report_date: str
    file_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    generated_at_local: str

    @model_validator(mode="after")
    def native_dates(self):
        require(date.fromisoformat(self.report_date).isoformat() == self.report_date,
                "FLEX_COVERAGE_INVALID", "Preserve the native report date.")
        generated = datetime.fromisoformat(self.generated_at_local)
        require(generated.tzinfo is None and generated.isoformat(timespec="seconds") == self.generated_at_local,
                "FLEX_COVERAGE_INVALID", "Preserve the native generation time without inventing a timezone.")
        return self


class FlexCoverage(FlexCoverageQuery):
    basis: Literal["RETAINED_FLEX_REPORT_DAYS"] = "RETAINED_FLEX_REPORT_DAYS"
    observed_at: str
    days: list[FlexCoveredDay] = Field(max_length=366)
    missing_dates: list[str] = Field(max_length=366)
    unresolved_refs: list[str] = Field(max_length=20000)
    complete: bool
    coverage_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def coherent(self):
        utc_datetime(self.observed_at)
        start, end = date.fromisoformat(self.from_date), date.fromisoformat(self.to_date)
        requested = {(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)}
        covered = [item.report_date for item in self.days]
        require(covered == sorted(set(covered)) and set(covered) <= requested and
                self.missing_dates == sorted(requested - set(covered)) and
                self.unresolved_refs == sorted(set(self.unresolved_refs)) and
                self.complete == (not self.missing_dates and not self.unresolved_refs),
                "FLEX_COVERAGE_INVALID", "Report coverage must preserve every missing date and pending fact.")
        require(digest(self.model_dump(mode="json", exclude={"observed_at", "coverage_hash"})) == self.coverage_hash,
                "FLEX_COVERAGE_INVALID", "Coverage differs from its source projection hash.")
        return self
