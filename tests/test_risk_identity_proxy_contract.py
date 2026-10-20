import httpx
import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.risk_api import (
    GlobalRiskHaltClearResponse, GlobalRiskHaltDiagnosticsResponse,
    AccountRiskIdentityDiagnostics, RiskServiceClient, RiskServiceResponseError,
)

IDENTITY = {"schemaVersion":"account-risk-identity.v2", "verified":True,
    "scopeHash":"v2:synthetic", "equityBaselineReady":True,
    "legacyIdentityUnverified":True, "tradeLossStreakEvidence":"VERIFIED"}


def test_old_clear_response_has_no_invented_identity_or_acknowledgement():
    response=GlobalRiskHaltClearResponse.model_validate({"cleared":False})
    assert response.riskIdentity is None and response.legacyCleared is None
    assert response.currentAccountRiskStillApplies is None


@pytest.mark.parametrize("field", ["verified", "equityBaselineReady", "legacyIdentityUnverified"])
def test_identity_boolean_proof_is_strict(field):
    with pytest.raises(ValidationError):
        AccountRiskIdentityDiagnostics.model_validate({**IDENTITY,field:"true"})


@pytest.mark.asyncio
async def test_acknowledgement_posts_only_versioned_route_and_does_not_retry_404():
    calls=[]
    async def transport(request):
        if request.url.path=='/healthz': return httpx.Response(200,json={"status":"ok"})
        calls.append(request)
        return httpx.Response(404,json={"detail":"Not Found"})
    client=RiskServiceClient('http://synthetic-risk',transport=httpx.MockTransport(transport),retry_attempts=3)
    try:
        with pytest.raises(RiskServiceResponseError) as caught:
            await client.acknowledge_legacy_global_halt('logical',expected_scope_hash='v2:synthetic',acknowledge_legacy_identity_unverified=True)
        assert caught.value.status_code==404 and len(calls)==1
        assert calls[0].url.path=='/risk/global-halt/acknowledge-legacy'
        assert dict(calls[0].url.params)=={'broker_account_id':'logical','expected_scope_hash':'v2:synthetic','acknowledge_legacy_identity_unverified':'true'}
    finally: await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed,scope', [(False,'v2:synthetic'),(True,''),(True,'   ')])
async def test_unconfirmed_or_missing_scope_never_sends(confirmed,scope):
    calls=[]
    async def transport(request):
        calls.append(request)
        return httpx.Response(500)
    client=RiskServiceClient('http://synthetic-risk',transport=httpx.MockTransport(transport))
    try:
        with pytest.raises(ValueError):
            await client.acknowledge_legacy_global_halt('logical',expected_scope_hash=scope,acknowledge_legacy_identity_unverified=confirmed)
        assert calls==[]
    finally: await client.aclose()
