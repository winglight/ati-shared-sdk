import asyncio
import httpx

from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.models import ExecutionTarget


def test_dormant_readiness_preserves_missing_retained_context_and_blockers():
    async def scenario():
        target=ExecutionTarget(account_id='synthetic',broker='ALPACA',environment='PAPER',profile_id='profile',expected_generation=19)
        result=dict(context=target.model_dump(mode='json'),retained_context=None,
            reason_codes=['ACCOUNT_OPTIONS_DISABLED','EXECUTION_TARGET_CHANGED'],policy_id=None,policy_expires_at=None,
            as_of='2026-10-20T09:00:00Z',execution_authority=False)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(200,content=canonical_bytes(result))),base_url='http://risk') as http:
            value=await OptionEntryClient('http://risk',service_token='synthetic-service-token',client=http).account_readiness(target)
        assert value.retained_context is None and value.reason_codes==result['reason_codes']
    asyncio.run(scenario())
