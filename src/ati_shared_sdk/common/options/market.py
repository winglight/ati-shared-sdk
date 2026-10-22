"""Local Market snapshots for frozen option legs; separate from research data."""

from typing import Literal
from datetime import timedelta

from pydantic import Field, model_validator, model_serializer

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import digest, utc_datetime
from .errors import require
from .models import ContractBinding, EconomicLeg, ExecutionTarget, Quote
from .service_http import OptionServiceHttpClient
from .market_reads import OptionMarketReadsClient


class OptionMarketContracts(EvidenceModel):
    context: ExecutionTarget
    legs: list[EconomicLeg] = Field(min_length=1, max_length=4)
    bindings: list[ContractBinding] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def exact_bindings(self):
        legs = {leg.leg_id: leg.contract.contract_id for leg in self.legs}
        require(len(legs) == len(self.legs) and len(set(legs.values())) == len(legs)
                and len({binding.leg_id for binding in self.bindings}) == len(self.bindings)
                and legs == {binding.leg_id: binding.contract_id for binding in self.bindings},
                "CONTRACT_MISMATCH", "A market query needs one exact binding per economic leg.")
        require(all((binding.broker, binding.environment, binding.profile_id, binding.generation) ==
            (self.context.broker, self.context.environment, self.context.profile_id, self.context.expected_generation)
            for binding in self.bindings), "EXECUTION_TARGET_CHANGED", "Market bindings differ from execution context.")
        return self


class OptionMarketQuery(OptionMarketContracts):
    purpose: Literal["ENTRY", "PROTECTION", "RESEARCH"]
    feed: Identifier | None = None
    max_age_ms: int = Field(ge=1, le=5000)
    max_leg_skew_ms: int = Field(ge=0, le=5000)


class OptionMarketEvidence(EvidenceModel):
    query: OptionMarketQuery
    recovery_context: ExecutionTarget | None = None
    snapshot_id: Identifier
    feed: Identifier
    quotes: list[Quote] = Field(max_length=4)
    missing_contract_ids: list[Identifier] = Field(max_length=4)
    observed_at: str
    expires_at: str
    capability_revision: Identifier
    capability_status: str
    executable: bool
    quality_reasons: list[str]
    snapshot_hash: Hash
    execution_shape: dict | None = None
    native_greeks: list[dict] = Field(default_factory=list, max_length=4)

    @model_serializer(mode="wrap")
    def preserve_quote_only_snapshot(self, handler):
        wire = handler(self)
        if self.recovery_context is None:
            wire.pop('recovery_context', None)
        if self.execution_shape is None:
            wire.pop("execution_shape", None)
        if not self.native_greeks:
            wire.pop("native_greeks", None)
        return wire

    @model_validator(mode="after")
    def verify(self):
        if self.recovery_context is not None:
            from .connection_recovery import check_recovery_targets
            check_recovery_targets(self.query.context, self.recovery_context)
            require(self.query.purpose != 'ENTRY', 'RECOVERY_REDUCE_ONLY', 'A recovered scope cannot authorize another opening.')
        if self.execution_shape is not None:
            from algo_trader_broker_sdk.options import option_from_payload
            from algo_trader_broker_sdk.options_capabilities import OptionShapeCapability
            option_from_payload(OptionShapeCapability, self.execution_shape)
        wanted = {leg.contract.contract_id for leg in self.query.legs}
        quoted = {quote.contract_id for quote in self.quotes}
        from algo_trader_broker_sdk.options import NativeGreekObservation, option_from_payload
        native = [option_from_payload(NativeGreekObservation, item) for item in self.native_greeks]
        require(len({item.canonical_id for item in native}) == len(native) and
                all(item.canonical_id in quoted and item.provider == self.query.context.broker
                    and utc_datetime(item.observed_at) <= utc_datetime(self.observed_at) for item in native),
                "MARKET_RESPONSE_INVALID", "Native Greeks differ from the observed contracts or source.")
        missing = set(self.missing_contract_ids)
        require(len(quoted) == len(self.quotes) and len(missing) == len(self.missing_contract_ids)
                and not quoted & missing and quoted | missing == wanted,
                "MARKET_RESPONSE_INVALID", "Each contract must have a quote or an explicit missing result.")
        require(all(quote.provider == self.query.context.broker and quote.feed == self.feed for quote in self.quotes),
                "MARKET_RESPONSE_INVALID", "Snapshot sources differ from the selected broker and feed.")
        require(self.query.feed in {None, self.feed} and utc_datetime(self.expires_at) <= utc_datetime(self.observed_at) + timedelta(milliseconds=self.query.max_age_ms),
                "MARKET_RESPONSE_INVALID", "Snapshot changed the feed or extended its quote lifetime.")
        require(not self.executable or not self.quality_reasons, "MARKET_RESPONSE_INVALID", "Blocked quotes cannot be executable.")
        require(self.snapshot_hash == digest(self.model_dump(mode="json", exclude={"snapshot_hash"})),
                "MARKET_RESPONSE_INVALID", "Snapshot contents changed.")
        return self


class OptionMarketClient(OptionMarketReadsClient, OptionServiceHttpClient):
    error_prefix = "OPTION_MARKET"

    async def model_inputs(self, request):
        from .model_market import OptionModelInputQuery, OptionModelInputEvidence
        request = OptionModelInputQuery.model_validate(request.model_dump(mode="json"))
        result = OptionModelInputEvidence.model_validate(await self._response(
            "/internal/options/v1/model-inputs",request.context,request.model_dump(mode="json")))
        require(result.query==request,"MODEL_INPUT_SCOPE_MISMATCH","Market returned another model input query.")
        return result

    async def calendar(self, request):
        from .market_calendar import OptionMarketCalendarEvidence, OptionMarketCalendarQuery
        request = OptionMarketCalendarQuery.model_validate(request.model_dump(mode="json"))
        result = OptionMarketCalendarEvidence.model_validate(await self._response(
            "/internal/options/v1/calendar", request.context, request.model_dump(mode="json")))
        require(result.query == request, "CALENDAR_RESPONSE_INVALID", "Market returned another calendar request.")
        return result

    async def snapshot(self, request: OptionMarketQuery) -> OptionMarketEvidence:
        request = OptionMarketQuery.model_validate(request.model_dump(mode="json"))
        result = OptionMarketEvidence.model_validate(await self._response(
            "/internal/options/v1/snapshots", request.context, request.model_dump(mode="json")))
        require(result.query == request, "MARKET_RESPONSE_INVALID", "Market returned another snapshot request.")
        return result
