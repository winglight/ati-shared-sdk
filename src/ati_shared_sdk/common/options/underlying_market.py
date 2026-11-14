"""Private scoped stock chart reads; separate from option execution evidence."""
from datetime import timedelta
from decimal import Decimal
from .symbols import UnderlyingSymbol
from typing import Literal

from pydantic import Field, field_validator, model_validator, model_serializer

from .account_evidence import EvidenceModel, Identifier
from .canonical import decimal_string, decimal_value, utc_datetime
from .errors import require
from .models import ExecutionTarget


class UnderlyingScope(EvidenceModel):
    context: ExecutionTarget
    underlying: UnderlyingSymbol


class UnderlyingHistoryQuery(UnderlyingScope):
    time_from: str
    time_to: str
    timeframe: Literal['1Min', '5Min', '15Min', '30Min', '1Hour', '1Day'] = '1Min'

    @model_validator(mode='after')
    def window(self):
        maximum = timedelta(days=370 if self.timeframe=='1Day' else 31) if self.timeframe in {'1Hour','1Day'} else timedelta(hours=25)
        require(timedelta(0) < utc_datetime(self.time_to) - utc_datetime(self.time_from) <= maximum,
                'UNDERLYING_WINDOW_INVALID', 'Stock chart window exceeds the selected timeframe limit.')
        return self


class UnderlyingBar(EvidenceModel):
    time: str
    open: str
    high: str
    low: str
    close: str
    volume: str | None

    @field_validator('open', 'high', 'low', 'close', 'volume')
    @classmethod
    def price(cls, value):
        if value is None: return value
        parsed = decimal_value(value)
        require(parsed >= 0, 'UNDERLYING_DATA_INVALID', 'Stock chart values must be nonnegative.')
        return decimal_string(parsed)

    @model_validator(mode='after')
    def shape(self):
        utc_datetime(self.time)
        require(Decimal(self.low) <= min(Decimal(self.open), Decimal(self.close))
                <= max(Decimal(self.open), Decimal(self.close)) <= Decimal(self.high),
                'UNDERLYING_DATA_INVALID', 'Stock OHLC values are inconsistent.')
        return self


class UnderlyingHistoryPage(UnderlyingHistoryQuery):
    bars: list[UnderlyingBar] = Field(max_length=1500)
    source: Identifier
    observed_at: str
    coverage: Literal['PARTIAL', 'UNAVAILABLE']
    display_only: Literal[True] = True

    @model_validator(mode='after')
    def range(self):
        utc_datetime(self.observed_at)
        start, end = utc_datetime(self.time_from), utc_datetime(self.time_to)
        times = [utc_datetime(bar.time) for bar in self.bars]
        require(all(start <= time < end for time in times) and times == sorted(set(times)),
                'UNDERLYING_DATA_INVALID', 'Stock chart times must be ordered, unique and in the requested window.')
        require(self.source == self.context.broker + ':native_stock_market',
                'EXECUTION_TARGET_CHANGED', 'Stock chart source differs from the requested broker.')
        return self


class UnderlyingQuote(UnderlyingScope):
    bid: str | None
    ask: str | None
    last: str | None
    as_of: str
    observed_at: str
    source: Identifier
    display_only: Literal[True] = True

    @field_validator('bid', 'ask', 'last')
    @classmethod
    def price(cls, value):
        if value is None: return value
        require(decimal_value(value) >= 0, 'UNDERLYING_DATA_INVALID', 'Stock quote prices must be nonnegative.')
        return decimal_string(decimal_value(value))

    @model_validator(mode='after')
    def times(self):
        require(utc_datetime(self.as_of) <= utc_datetime(self.observed_at), 'UNDERLYING_DATA_INVALID', 'Stock quote time is in the future.')
        require(self.source == self.context.broker + ':native_stock_market',
                'EXECUTION_TARGET_CHANGED', 'Stock quote source differs from the requested broker.')
        return self


class UnderlyingSnapshot(UnderlyingQuote):
    price_quality: Literal['CURRENT', 'DELAYED', 'FROZEN', 'UNKNOWN'] | None = None

    @model_serializer(mode='wrap')
    def legacy_wire(self, handler):
        payload = handler(self)
        if self.price_quality is None:
            payload.pop('price_quality', None)
        return payload

    feed: str = Field(min_length=1)
    quote_time_basis: Literal['PROVIDER_QUOTE', 'PROVIDER_SNAPSHOT']
    bid_size: str | None
    ask_size: str | None
    research_only: Literal[True] = True

    @field_validator('bid_size', 'ask_size')
    @classmethod
    def size(cls, value):
        if value is None: return None
        require(decimal_value(value) >= 0, 'UNDERLYING_DATA_INVALID', 'Stock quote sizes must be nonnegative.')
        return decimal_string(decimal_value(value))


class UnderlyingSubscription(UnderlyingScope):
    owner_id: Identifier
    lease_seconds: int = Field(default=15, ge=5, le=60)


class UnderlyingLease(UnderlyingSubscription):
    subscription_id: Identifier
    stream_ref: Identifier
    expires_at: str

    @model_validator(mode='after')
    def expiry(self):
        utc_datetime(self.expires_at)
        return self


class UnderlyingControl(UnderlyingScope):
    owner_id: Identifier
    subscription_id: Identifier


def validate_history(query, page):
    require(all(page.model_dump()[name] == value for name, value in query.model_dump().items()),
            'UNDERLYING_RESPONSE_INVALID', 'Stock chart response differs from the requested scope/window.')
    return page


def current_underlying_quote(quote):
    """Use normalized adapter quality, retaining conservative generic feed denials."""
    return (quote.price_quality == 'CURRENT' and quote.feed.upper() != 'UNKNOWN'
        and not any(kind in quote.feed.upper() for kind in ('DELAYED', 'FROZEN')))


def protective_underlying_price(quote, spec, market, now):
    """Qualify a native snapshot for a protective trigger, never a bar/last price."""
    require(quote is not None, 'UNDERLYING_QUOTE_UNAVAILABLE', 'Native underlying bid/ask is required.')
    from .underlying_reference import UnderlyingResearchReference
    require(not isinstance(quote, UnderlyingResearchReference), 'UNDERLYING_REFERENCE_RESEARCH_ONLY',
            'Retained research observations cannot authorize a protective trigger.')
    quote = UnderlyingSnapshot.model_validate(quote.model_dump(mode='json'))
    require(quote.context == spec.execution_target and quote.underlying == spec.legs[0].contract.underlying,
            'PROTECTION_SCOPE_CONFLICT', 'Underlying evidence must use the frozen account and symbol.')
    require(current_underlying_quote(quote),
            'UNDERLYING_QUOTE_UNAVAILABLE', 'Adapter-confirmed current underlying quotes are required for protection.')
    require(quote.bid is not None and quote.ask is not None and 0 < decimal_value(quote.bid) <= decimal_value(quote.ask)
            and quote.bid_size is not None and quote.ask_size is not None
            and min(decimal_value(quote.bid_size), decimal_value(quote.ask_size)) > 0,
            'UNDERLYING_QUOTE_UNAVAILABLE', 'Positive uncrossed bid/ask and sizes are required.')
    stamp = utc_datetime(quote.as_of)
    require(0 <= (now-stamp).total_seconds()*1000 <= spec.entry_policy.max_quote_age_ms
            and all(abs((stamp-utc_datetime(leg.as_of)).total_seconds())*1000 <= spec.entry_policy.max_leg_skew_ms for leg in market.quotes),
            'UNDERLYING_QUOTE_STALE', 'Underlying and option prices must be fresh and synchronized.')
    return decimal_string((decimal_value(quote.bid)+decimal_value(quote.ask))/2)
