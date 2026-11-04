"""Provider-neutral model reference query and independently scoped evidence."""
from datetime import date
from .symbols import UnderlyingSymbol
from pydantic import Field,model_validator
from .account_evidence import EvidenceModel,account_key
from .canonical import digest,utc_datetime
from .errors import require
from .models import ExecutionTarget
from .reference_inputs import OptionReferenceInput

DATASETS=frozenset({'RATES','DIVIDENDS','TRADING_CALENDAR'})


class LocalReferenceQuery(EvidenceModel):
    context: ExecutionTarget
    underlying: UnderlyingSymbol
    through: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')

    @model_validator(mode='after')
    def valid_date(self):
        date.fromisoformat(self.through)
        return self


class LocalReferenceEvidence(EvidenceModel):
    query: LocalReferenceQuery
    documents: list[OptionReferenceInput] = Field(min_length=3, max_length=3)
    provenance: dict
    observed_at: str
    content_hash: str
    execution_authority: bool = False

    @model_validator(mode='after')
    def verify(self):
        require(not self.execution_authority and {d.dataset_kind for d in self.documents} == DATASETS,
            'MODEL_INPUT_MISSING', 'All three research references are required.')
        require(self.provenance.get('environment') == 'local', 'MODEL_INPUT_SOURCE_MISMATCH',
            'Local model references must be collected in the Local environment.')
        for d in self.documents:
            require(d.provider_connection_id == self.query.context.profile_id and
                d.entitlement_scope == account_key(self.query.context) and d.underlying == self.query.underlying and
                d.checked_at <= utc_datetime(self.observed_at),
                'MODEL_INPUT_SOURCE_MISMATCH', 'Reference response changed the local account, symbol or receipt time.')
        require(self.content_hash == digest(self.model_dump(mode='json', by_alias=True, exclude={'content_hash'})),
            'CONTENT_HASH_CONFLICT', 'Reference response changed.')
        return self
