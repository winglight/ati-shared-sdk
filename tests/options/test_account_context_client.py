import asyncio
import httpx
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.admission_activation import AccountAdmissionActivate
from ati_shared_sdk.common.options.canonical import canonical_bytes,digest
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget


@pytest.mark.parametrize('tamper',[None,'context','command_id','request_hash','execution_authority'])
def test_reconcile_checks_exact_receipt_and_never_retries(tamper):
    async def scenario():
        target=ExecutionTarget(account_id='synthetic',broker='ALPACA',environment='PAPER',profile_id='profile',expected_generation=19)
        request=AccountAdmissionActivate(context=target,command_id='reconcile')
        result=dict(context=target.model_dump(mode='json'),command_id='reconcile',request_hash=digest(request.model_dump(mode='json')),
            account_checkpoint='a'*64,budget_revision=1,evidence_hash='b'*64,reconciled_at='2026-10-20T09:00:00Z',execution_authority=False)
        if tamper=='context':
            result['context']['expected_generation']=20
        elif tamper=='execution_authority':
            result[tamper]=True
        elif tamper:
            result[tamper]='c'*64
        calls=[]
        def handle(req):
            calls.append(req)
            assert req.url.path=='/internal/exposure/v1/accounts/reconcile'
            assert req.content==canonical_bytes(request.model_dump(mode='json'))
            return httpx.Response(200,content=canonical_bytes(result))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle),base_url='http://risk') as http:
            client=OptionEntryClient('http://risk',service_token='synthetic-service-token',client=http)
            if tamper:
                with pytest.raises((OptionDomainError,ValidationError)):
                    await client.reconcile_account(request)
            else:
                assert (await client.reconcile_account(request)).execution_authority is False
        assert len(calls)==1
    asyncio.run(scenario())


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
