"""Shared, versioned reference documents; qualification is separate from model certification."""
from datetime import date, datetime, timezone
from decimal import Decimal
from .symbols import UnderlyingSymbol
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator, model_serializer
from .canonical import decimal_string

class OptionQueryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

def require_utc(value):
    if value.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def decimal_input(value, *, positive=False):
    if not isinstance(value, str):
        raise ValueError("reference decimal must be a string")
    try:
        number = Decimal(value)
    except ArithmeticError as exc:
        raise ValueError("invalid reference decimal") from exc
    if not number.is_finite() or positive and number < 0:
        raise ValueError("invalid reference decimal")
    return decimal_string(number)


class RatePoint(OptionQueryModel):
    tenor_seconds: int = Field(gt=0)
    zero_rate: str

    @model_validator(mode="after")
    def valid(self):
        self.zero_rate = decimal_input(self.zero_rate)
        return self


class CashDividend(OptionQueryModel):
    ex_at: datetime
    announced_at: datetime
    amount: str
    currency: Literal["USD"] = "USD"

    @model_validator(mode="after")
    def valid(self):
        self.ex_at, self.announced_at = require_utc(self.ex_at), require_utc(self.announced_at)
        self.amount = decimal_input(self.amount, positive=True)
        if self.announced_at > self.ex_at:
            raise ValueError("dividend announcement follows ex time")
        return self


class OptionTradingSession(OptionQueryModel):
    trade_date: date
    timezone: Literal["America/New_York"] = "America/New_York"
    closed: bool = False
    open_at: datetime | None = None
    option_last_trade_at: datetime | None = None
    broker_open_cutoff_at: datetime | None = None
    broker_close_cutoff_at: datetime | None = None
    exercise_cutoff_at: datetime | None = None

    @model_validator(mode="after")
    def valid(self):
        from zoneinfo import ZoneInfo
        values = ("open_at", "option_last_trade_at", "broker_open_cutoff_at", "broker_close_cutoff_at", "exercise_cutoff_at")
        for name in values:
            value = getattr(self, name)
            if value:
                value = require_utc(value)
                if value.astimezone(ZoneInfo(self.timezone)).date() != self.trade_date:
                    raise ValueError("session time differs from trading date")
                setattr(self, name, value)
        if self.closed:
            if any(getattr(self, name) for name in values):
                raise ValueError("closed session cannot carry trading times")
        elif not self.open_at or not self.option_last_trade_at or self.open_at >= self.option_last_trade_at:
            raise ValueError("explicit option session bounds required")
        if not self.closed and any(value and not self.open_at <= value <= self.option_last_trade_at
            for value in (self.broker_open_cutoff_at, self.broker_close_cutoff_at)):
            raise ValueError("broker trading cutoff exceeds option session")
        return self


class OptionReferenceInput(OptionQueryModel):
    schema_: Literal["option.reference-input/v1"] = Field(alias="schema")
    provider_connection_id: str = Field(min_length=1, max_length=191)
    entitlement_scope: str = Field(min_length=1, max_length=128)
    dataset_kind: Literal["DIVIDENDS", "RATES", "TRADING_CALENDAR"]
    underlying: UnderlyingSymbol
    source_url: HttpUrl
    source_revision: str = Field(min_length=1, max_length=128)
    checked_at: datetime
    valid_from: datetime
    valid_to: datetime
    currency: Literal["USD"] = "USD"
    coverage_complete: bool
    research_assumptions: list[str] = Field(default_factory=list, max_length=10)
    rate_as_of: datetime | None = None
    compounding: Literal["CONTINUOUS"] | None = None
    day_count: Literal["ACT_365F"] | None = None
    rate_points: list[RatePoint] = Field(default_factory=list, max_length=1000)
    dividends: list[CashDividend] = Field(default_factory=list, max_length=1000)
    sessions: list[OptionTradingSession] = Field(default_factory=list, max_length=370)

    @model_serializer(mode='wrap')
    def preserve_legacy_reference_hash(self, handler):
        wire = handler(self)
        if not self.research_assumptions: wire.pop('research_assumptions', None)
        return wire

    @model_validator(mode="after")
    def valid(self):
        self.checked_at, self.valid_from, self.valid_to = (require_utc(value) for value in (self.checked_at, self.valid_from, self.valid_to))
        if self.valid_from >= self.valid_to:
            raise ValueError("reference validity is empty")
        if self.dataset_kind == "RATES":
            if not self.rate_points or not self.rate_as_of or self.compounding != "CONTINUOUS" or self.day_count != "ACT_365F" or self.dividends or self.sessions:
                raise ValueError("rates require an explicit continuous zero curve")
            self.rate_as_of = require_utc(self.rate_as_of)
            tenors = [point.tenor_seconds for point in self.rate_points]
            if tenors != sorted(set(tenors)) or self.rate_as_of > self.checked_at:
                raise ValueError("invalid zero curve observation/tenors")
        elif self.rate_points or self.rate_as_of or self.compounding or self.day_count:
            raise ValueError("rate fields only apply to RATES")
        if self.dataset_kind == "DIVIDENDS":
            if self.sessions or any(item.announced_at > self.checked_at or not self.valid_from <= item.ex_at <= self.valid_to for item in self.dividends):
                raise ValueError("dividend is outside verified source coverage")
            if len({item.ex_at for item in self.dividends}) != len(self.dividends):
                raise ValueError("duplicate dividend ex time")
        elif self.dividends:
            raise ValueError("dividend fields only apply to DIVIDENDS")
        if self.dataset_kind == "TRADING_CALENDAR":
            if not self.sessions or len({item.trade_date for item in self.sessions}) != len(self.sessions):
                raise ValueError("calendar requires unique explicit session dates")
            from zoneinfo import ZoneInfo
            first, last = self.valid_from.astimezone(ZoneInfo("America/New_York")).date(), self.valid_to.astimezone(ZoneInfo("America/New_York")).date()
            dates = {item.trade_date for item in self.sessions}
            if any(day < first or day > last for day in dates) or self.coverage_complete and len(dates) != (last - first).days + 1:
                raise ValueError("calendar coverage requires every date, including explicit closed dates")
        elif self.sessions:
            raise ValueError("session fields only apply to TRADING_CALENDAR")
        return self

