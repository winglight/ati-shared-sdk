"""Bounded, research-only messages for the owner-bound Local Options queue."""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


COMPONENT = "OPTIONS_RESEARCH"
KIND = "QQQ_OPTION_STUDY"
NATIVE_KIND = "options.qqq_intraday_study.v1"
CAPABILITY = "options.qqq.archive"
COMMAND = ["python3", "-m", "ati_options.historical_ev.worker_job"]
ARTIFACT = "OPTION_STUDY_RECEIPT"
MAX_MANIFESTS = 24
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Cash = Annotated[str, Field(pattern=r"^-?[0-9]{1,32}(\.[0-9]{1,12})?$")]
Count = Annotated[int, Field(strict=True, ge=0)]
Outcome = Literal["BLOCKED", "NO_CANDIDATE", "NO_SIMULATED_FILL", "ENTRY_QUOTES_UNOBSERVED", "EXIT_UNRESOLVED", "CLOSED"]


class StudyPacket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["QQQ_OPTION_STUDY"]
    studyId: Hash
    hypothesis: str = Field(default="", max_length=500)


class StudySubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environmentId: str = Field(min_length=1, max_length=128)
    studyId: Hash
    hypothesis: str = Field(default="", max_length=500)


class StudyOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    studyId: Hash
    archiveRef: Hash
    developmentFrom: date
    developmentTo: date
    confirmationFrom: date
    confirmationTo: date
    signal: Literal["BREAKOUT_RETEST", "FAILED_BREAKOUT"]
    pricing: Literal["NATURAL", "MID", "CHASE"]
    exitRule: Literal["FIXED", "TARGET_TRAIL", "PROFIT_LOCK"]
    quoteMode: Literal["EVENT", "MINUTE"]

    @model_validator(mode="after")
    def chronological(self):
        if not self.developmentFrom <= self.developmentTo < self.confirmationFrom <= self.confirmationTo:
            raise ValueError("Study windows must be ordered and disjoint")
        return self


class StudySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    planned_days: Count
    incomplete_days: Count
    closed_cycles: Count
    winning_cycles: Count
    avg_daily_net_cash: Cash | None
    avg_daily_all_cost_cash: Cash | None
    target_daily_net_cash: Cash
    outcome_counts: dict[Outcome, Count]
    confirmation_status: Literal["REPLAYED", "NOT_RUN_DEVELOPMENT_INSUFFICIENT"] | None = None
    exit_timing_basis: Literal["SIMULATED_EVENT_CLOCK", "MINUTE_INTERVAL_ONLY"] | None = None

    @model_validator(mode="after")
    def consistency(self):
        if self.incomplete_days > self.planned_days or self.winning_cycles > self.closed_cycles:
            raise ValueError("Study counts differ from the reported totals")
        if self.confirmation_status == "REPLAYED" and self.exit_timing_basis is None:
            raise ValueError("Replayed confirmation must label the exit timing")
        if self.confirmation_status == "NOT_RUN_DEVELOPMENT_INSUFFICIENT" and (
                any((self.planned_days, self.closed_cycles, self.outcome_counts))
                or any(value is not None for value in (
                    self.exit_timing_basis, self.avg_daily_net_cash, self.avg_daily_all_cost_cash))):
            raise ValueError("Skipped confirmation cannot include simulated results")
        return self


class StudyReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    study_id: Hash
    receipt_hash: Hash
    research_only: Literal[True]
    summary: StudySummary


def task_request(study_id, authorized_workers, image_template_id):
    StudyPacket(kind=KIND, studyId=study_id)
    if not authorized_workers or not image_template_id:
        raise ValueError("Options research needs an enrolled Local worker")
    return dict(upstreamService="strategy-studio", upstreamTaskRef=f"qqq-intraday:{study_id}", taskType=NATIVE_KIND,
        inputArtifacts=[dict(artifactType="OPTION_STUDY_MANIFEST", contentHash=study_id, storageUri=f"local-study:{study_id}")],
        outputContract={"artifactType": ARTIFACT}, requiredCapabilities=[CAPABILITY], allowedLocations=["LOCAL"],
        allowedWorkerIds=sorted(set(authorized_workers)), imageTemplateId=image_template_id, command=COMMAND, maxAttempts=2)


def project_receipt(study_id, result):
    artifacts = result.get("outputArtifacts") or []
    metrics = result.get("metrics") or {}
    if (len(artifacts) != 1 or artifacts[0].get("artifactType") != ARTIFACT
            or artifacts[0].get("storageUri") != f"local-study-result:{study_id}"
            or metrics.get("study_id") != study_id or metrics.get("research_only") is not True):
        raise ValueError("Worker receipt differs from the submitted study")
    summary = {key: metrics[key] for key in metrics.keys() - {"study_id", "research_only"}}
    return StudyReceipt(study_id=study_id, receipt_hash=artifacts[0].get("contentHash"),
                        research_only=True, summary=summary).model_dump(mode="json")
