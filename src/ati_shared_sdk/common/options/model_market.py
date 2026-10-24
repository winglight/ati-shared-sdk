"""Private Market-owned model inputs; reads never grant execution authority."""
from datetime import timedelta
from typing import Literal

from pydantic import Field, field_validator, model_validator, model_serializer
from .account_evidence import EvidenceModel, Hash
from .canonical import decimal_value, digest, utc_datetime
from .errors import require
from .market import OptionMarketQuery, OptionMarketEvidence
from .model_pricing import ModelResearchInputs, UnderlyingThreshold, TargetProfitCap
from .stress_pricing import StressScenarioCap
from .underlying_market import UnderlyingSnapshot
from .valuation import MODEL_VERSION


class OptionModelInputQuery(OptionMarketQuery):
    groups: int = Field(ge=1, le=2**53-1)
    risk_budget_cash: str
    expected_reference_sha256: Hash | None = None
    threshold: UnderlyingThreshold | None = None
    profit_cap: TargetProfitCap | None = None
    stress_cap: StressScenarioCap | None = None

    @model_serializer(mode='wrap')
    def wire(self,handler):
        result=handler(self)
        if self.stress_cap is None:result.pop('stress_cap',None)
        return result

    @field_validator('risk_budget_cash')
    @classmethod
    def budget(cls, value):
        require(decimal_value(value)>0, 'MODEL_TOLERANCE_INVALID', 'Model cash tolerance budget must be positive.')
        return value

    def market_query(self):
        return OptionMarketQuery.model_validate({name:getattr(self,name) for name in OptionMarketQuery.model_fields})


class OptionModelInputEvidence(EvidenceModel):
    query: OptionModelInputQuery
    market: OptionMarketEvidence
    underlying: UnderlyingSnapshot
    model_inputs: ModelResearchInputs
    source: dict
    observed_at: str
    expires_at: str
    evidence_hash: Hash
    execution_authority: Literal[False] = False

    @model_validator(mode='after')
    def verify(self):
        q, inputs, native = self.query, self.model_inputs, self.underlying
        now, end = utc_datetime(self.observed_at), utc_datetime(self.expires_at)
        require(self.market.query==q.market_query() and native.context==q.context and
            native.underlying==q.legs[0].contract.underlying and inputs.underlying_quote.underlying==native.underlying,
            'MODEL_INPUT_SCOPE_MISMATCH', 'Model response must retain the full requested context and basket.')
        require(inputs.underlying_quote.bid==native.bid and inputs.underlying_quote.ask==native.ask and
            inputs.underlying_quote.as_of==native.as_of and inputs.underlying_quote.source==native.source and
            inputs.threshold==q.threshold and inputs.profit_cap==q.profit_cap and inputs.stress_cap==q.stress_cap,
            'MODEL_INPUT_CHANGED', 'Model response changed the native underlying quote or fixed terms.')
        by_id={v.contract.contract_id:v for v in inputs.valuations}
        quotes={v.contract_id:v for v in self.market.quotes}
        research=q.purpose=='RESEARCH'
        require(set(by_id)=={leg.contract.contract_id for leg in q.legs}, 'MODEL_CONTRACT_MISMATCH', 'Model inputs need exactly the fixed legs.')
        for leg in q.legs:
            item,quote=by_id[leg.contract.contract_id],quotes.get(leg.contract.contract_id)
            native_iv=(research and quote is not None and quote.greeks_source is not None
                and item.sigma==quote.iv_decimal and item.iv_as_of==quote.greeks_as_of
                and item.iv_source=='NATIVE_RESEARCH:'+quote.provider+':'+quote.feed+':'+quote.greeks_source)
            require(quote is not None and item.contract==leg.contract and (native_iv or item.iv_as_of==quote.as_of and
                item.iv_source=='BOUNDED_QUOTE_INVERSION:'+quote.provider+':'+quote.feed) and
                item.tolerance.contract_quantity==abs(leg.ratio)*q.groups and item.tolerance.risk_budget_cash==q.risk_budget_cash,
                'MODEL_INPUT_CHANGED', 'Model input identities, IV provenance, groups or tolerance changed.')
        pin=self.source.get('source_pin',{})
        require(pin.get('option_snapshot_hash')==self.market.snapshot_hash and pin.get('model_version')==MODEL_VERSION and
            pin.get('underlying_feed')==native.feed and pin.get('underlying_quote_at')==native.as_of and
            self.source.get('input_basis')=='SERVER_REFERENCES_AND_NATIVE_QUOTES' and self.source.get('execution_authority') is False,
            'MODEL_INPUT_CHANGED', 'Model source pin must bind the exact option snapshot and native feed.')
        require(q.expected_reference_sha256 is None or q.expected_reference_sha256==self.source.get('reference_file_sha256'),
            'MODEL_SOURCE_CHANGED', 'Model response uses another reference file version.')
        if research:
            require(pin.get('quote_basis')=='LAST_KNOWN_RESEARCH_OBSERVATION' and not self.market.executable,
                'MODEL_INPUT_CHANGED','Research model evidence must remain explicitly nonexecutable.')
            require(utc_datetime(self.market.observed_at)<=now,'MODEL_INPUT_STALE','Research observation is in the future.')
            limits=[now+timedelta(milliseconds=q.max_age_ms)]
        else:
            limits=[utc_datetime(self.market.expires_at),utc_datetime(native.as_of)+timedelta(milliseconds=q.max_age_ms)]
            limits.extend(utc_datetime(item.iv_as_of)+timedelta(milliseconds=q.max_age_ms) for item in inputs.valuations)
        require(utc_datetime(native.observed_at)<=now<end<=min(limits),
            'MODEL_INPUT_STALE', 'Model response extended native quote or input validity.')
        require(self.evidence_hash==digest(self.model_dump(mode='json',exclude={'evidence_hash'})),
            'CONTENT_HASH_CONFLICT', 'Model input evidence changed.')
        return self
