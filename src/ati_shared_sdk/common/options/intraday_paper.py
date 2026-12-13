"""Authenticated Options authority checked at the final native PAPER send boundary."""

from .account_evidence import EvidenceModel, Identifier
from .canonical import utc_datetime
from .errors import require
from .models import ExecutionTarget
from .service_http import OptionServiceHttpClient


class PaperEntryAuthorityQuery(EvidenceModel):
    order_id: Identifier
    context: ExecutionTarget


class PaperEntryAuthorityClient(OptionServiceHttpClient):
    error_prefix = 'OPTION_PAPER_AUTHORITY'

    async def verify(self, order_id, target):
        query = PaperEntryAuthorityQuery(order_id=order_id, context=target)
        result = await self._response('/internal/options/v1/intraday/paper-authority', target,
                                      query.model_dump(mode='json'))
        require(result.get('order_id') == order_id and result.get('context') == target.model_dump(mode='json'),
                'PAPER_GRANT_SCOPE_CHANGED', 'Paper authority responded for another order or account.')
        return utc_datetime(result['valid_until'])
