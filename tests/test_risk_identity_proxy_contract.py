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


@pytest.mark.asyncio
@pytest.mark.parametrize("with_execution_mode", [False, True])
async def test_settings_proxy_preserves_backend_owned_defaults_and_version(with_execution_mode):
    settings = {'max_drawdown_ratio': .05, 'max_loss_streak_trades': 3,
        'consecutive_loss_days_threshold': 2, 'halt_duration_days': 1,
        'single_trade_max_loss': None, 'daily_max_loss': None, 'weekend_force_close': False}
    defaults = dict(settings)
    if with_execution_mode:
        settings["stop_loss_execution"] = "risk_market"
        defaults["stop_loss_execution"] = "broker_stp"

    async def transport(request):
        if request.url.path == '/healthz': return httpx.Response(200, json={'status': 'ok'})
        return httpx.Response(200, json={'broker_account_id': 'logical', 'settings': settings,
            'defaults': defaults, 'defaultsVersion': 'account-risk.v1'})
    client = RiskServiceClient('http://synthetic-risk', transport=httpx.MockTransport(transport))
    try:
        response = await client.get_global_settings('logical')
        assert response.defaults.model_dump(exclude_unset=True) == defaults
        assert response.settings.model_dump(exclude_unset=True) == settings
        assert response.defaultsVersion == 'account-risk.v1'
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_diagnostics_proxy_preserves_missing_policy_instead_of_failing_or_inventing_thresholds():
    payload = {'daily_halt': False, 'halt_active': False, 'halt_until': None,
        'timestamp': '2026-10-23T04:00:00Z',
        'settings_status': 'ACCOUNT_RISK_SETTINGS_REQUIRED', 'evaluation_status': 'NOT_EVALUATED',
        'settings_problem': {'reason': 'missing', 'fields': ['max_drawdown_ratio']},
        'thresholds': {'max_drawdown_ratio': None, 'max_loss_streak_trades': None,
            'consecutive_loss_days_threshold': None},
        'metrics': {'drawdown_ratio': .0333, 'loss_streak_trades': 0, 'loss_streak_days': 2},
        'triggers': {'drawdown': None, 'loss_streak_trades': None, 'loss_streak_days': None}}
    async def transport(request):
        assert request.method == 'GET'
        assert request.url.path == '/risk/global-halt/diagnostics'
        assert request.url.params['broker_account_id'] == 'logical'
        return httpx.Response(200, json=payload)
    client = RiskServiceClient('http://synthetic-risk', transport=httpx.MockTransport(transport))
    try:
        result = await client.get_global_halt_diagnostics('logical')
        assert result.settings_status == 'ACCOUNT_RISK_SETTINGS_REQUIRED'
        assert result.evaluation_status == 'NOT_EVALUATED'
        assert result.thresholds.max_drawdown_ratio is None
        assert result.triggers.drawdown is None
        assert not result.daily_halt and not result.halt_active
        assert result.settings_problem == payload['settings_problem']
    finally:
        await client.aclose()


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
