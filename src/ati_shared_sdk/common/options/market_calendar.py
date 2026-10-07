"""Calendar evidence and deterministic daily deadlines for Local options."""

from datetime import timedelta

from pydantic import Field, model_validator
from algo_trader_broker_sdk.options import option_from_payload
from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options_calendar import OptionCalendar, calendar_date

from .account_evidence import EvidenceModel, Hash, account_key
from .canonical import digest, utc_datetime, utc_string
from .economics import session_deadlines
from .errors import OptionDomainError, require
from .market import OptionMarketContracts


class OptionMarketCalendarQuery(OptionMarketContracts):
    trade_date: str
    close_buffer_seconds: int = Field(default=900, ge=0, le=86400)
    broker_buffer_seconds: int = Field(default=900, ge=0, le=86400)
    entry_buffer_seconds: int = Field(default=900, ge=1, le=86400)

    @model_validator(mode="after")
    def valid_day(self):
        try:
            calendar_date(self.trade_date)
        except BrokerContractError as exc:
            raise OptionDomainError("MARKET_REQUEST_INVALID", "A valid trade date is required.") from exc
        return self


class OptionMarketCalendarEvidence(EvidenceModel):
    query: OptionMarketCalendarQuery
    calendar: dict
    due_at: str | None
    entry_deadline: str | None
    capability_status: str
    expires_at: str
    reason_codes: list[str]
    evidence_hash: Hash

    @model_validator(mode="after")
    def verify(self):
        calendar = option_from_payload(OptionCalendar, self.calendar)
        target = self.query.context
        require(calendar.trade_date == self.query.trade_date and calendar.scope.execution_target == account_key(target)
                and (calendar.scope.account, calendar.scope.profile_id, calendar.scope.expected_generation, calendar.scope.environment)
                == (target.account_id, target.profile_id, target.expected_generation, target.environment.lower())
                and {row.canonical_id for row in calendar.sessions} == {leg.contract.contract_id for leg in self.query.legs},
                "CALENDAR_RESPONSE_INVALID", "Calendar differs from the exact requested plan.")
        require(utc_datetime(self.expires_at) <= utc_datetime(calendar.expires_at), "CALENDAR_RESPONSE_INVALID", "Calendar lifetime was extended.")
        due, entry, reasons = calendar_deadlines(self.query, calendar, self.capability_status)
        require((self.due_at, self.entry_deadline, self.reason_codes) == (due, entry, reasons), "CALENDAR_RESPONSE_INVALID", "Calendar policy calculation differs.")
        require(self.evidence_hash == digest(self.model_dump(mode="json", exclude={"evidence_hash"})), "CALENDAR_RESPONSE_INVALID", "Calendar evidence contents changed.")
        return self


def calendar_deadlines(query, calendar, capability_status):
    reasons = {reason for row in calendar.sessions for reason in row.reason_codes}
    required = "LIVE_CERTIFIED" if query.context.environment == "LIVE" else "PAPER_CERTIFIED"
    if capability_status != required: reasons.add("CALENDAR_CAPABILITY_NOT_CERTIFIED")
    # Evaluate evidence validity against its original observation. Runtime
    # consumers additionally check expires_at before authorizing any action.
    observed = utc_datetime(calendar.observed_at)
    if any(not utc_datetime(source.valid_from) <= observed < utc_datetime(source.valid_until) for source in calendar.sources):
        reasons.add("CALENDAR_RULE_REVIEW_REQUIRED")
    if reasons: return None, None, sorted(reasons)
    deadlines = []
    try:
        for row in calendar.sessions:
            close = utc_datetime(row.session_close_at)
            limits = session_deadlines(session_open=utc_datetime(row.session_open_at), session_close=close,
                broker_cutoff=utc_datetime(row.broker_close_cutoff_at), last_trade_at=close,
                close_buffer_seconds=query.close_buffer_seconds, broker_buffer_seconds=query.broker_buffer_seconds,
                entry_buffer_seconds=query.entry_buffer_seconds)
            # session_close is this broker's available session, not a claim
            # that all exchanges or contracts stop trading at that instant.
            entry = min(limits.entry_deadline, utc_datetime(row.broker_entry_cutoff_at) - timedelta(seconds=query.entry_buffer_seconds))
            require(utc_datetime(row.session_open_at) < entry < limits.due_at, "ENTRY_WINDOW_CLOSED", "No entry window remains.")
            deadlines.append((limits.due_at, entry))
    except OptionDomainError as exc:
        return None, None, [exc.code]
    return utc_string(min(item[0] for item in deadlines)), utc_string(min(item[1] for item in deadlines)), []
