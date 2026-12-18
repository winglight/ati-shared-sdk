"""Authenticated Options authority checked at the final native PAPER send boundary."""
import re

from pydantic import model_serializer, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import utc_datetime
from .errors import require
from .models import ExecutionTarget
from .service_http import OptionServiceHttpClient


COPILOT_PAPER_PREFIX = 'auto_cp_'


def copilot_paper_order(order_id):
    # Legacy automatic IDs are auto_ followed by hexadecimal digits only.
    if not order_id.startswith(COPILOT_PAPER_PREFIX):
        return False
    require(re.fullmatch(r'[0-9a-f]{48}', order_id[len(COPILOT_PAPER_PREFIX):]) is not None,
            'PAPER_SCOPE_INVALID', 'Invalid scheduled Copilot order identity.')
    return True


class PaperEntryAuthorityQuery(EvidenceModel):
    order_id: Identifier
    context: ExecutionTarget
    plan_hash: Hash | None = None

    @model_serializer(mode='wrap')
    def preserve_original_query(self, handler):
        value = handler(self)
        if self.plan_hash is None:
            value.pop('plan_hash', None)
        return value

    @model_validator(mode='after')
    def exact_order(self):
        require(copilot_paper_order(self.order_id) == (self.plan_hash is not None),
                'PAPER_GRANT_SCOPE_CHANGED', 'The scheduled order must identify its frozen execution plan.')
        return self


class PaperEntryAuthorityClient(OptionServiceHttpClient):
    error_prefix = 'OPTION_PAPER_AUTHORITY'

    async def verify(self, order_id, target, *, plan_hash=None):
        query = PaperEntryAuthorityQuery(order_id=order_id, context=target, plan_hash=plan_hash)
        result = await self._response('/internal/options/v1/intraday/paper-authority', target,
                                      query.model_dump(mode='json'))
        require(result.get('order_id') == order_id and result.get('context') == target.model_dump(mode='json')
                and result.get('plan_hash') == plan_hash,
                'PAPER_GRANT_SCOPE_CHANGED', 'Paper authority responded for another order, plan or account.')
        return utc_datetime(result['valid_until'])
