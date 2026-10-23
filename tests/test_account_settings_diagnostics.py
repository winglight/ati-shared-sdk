"""Missing policy is observable, not an HTTP/SDK failure or false PASS."""
import httpx
import pytest
from ati_shared_sdk.common.risk_api import RiskServiceClient


@pytest.mark.asyncio
@pytest.mark.parametrize('halted', [False, True])
async def test_client_preserves_unknown_current_evaluation_and_historical_halt(halted):
    payload = {
        'daily_halt': halted, 'halt_active': halted, 'timestamp': '2026-10-23T00:00:00Z',
        'settings_status': 'ACCOUNT_RISK_SETTINGS_REQUIRED',
        'evaluation_status': 'NOT_EVALUATED',
        'settings_problem': {'reason': 'missing', 'fields': ['max_drawdown_ratio']},
        'thresholds': {'max_drawdown_ratio': None, 'max_loss_streak_trades': None,
                       'consecutive_loss_days_threshold': None},
        'metrics': {'drawdown_ratio': .04, 'loss_streak_trades': 0, 'loss_streak_days': 0},
        'triggers': {'drawdown': None, 'loss_streak_trades': None, 'loss_streak_days': None},
        'trigger_snapshot': {'triggers': {'drawdown': True, 'loss_streak_trades': False,
                                         'loss_streak_days': False}},
    }
    async def transport(request):
        return httpx.Response(200, json={'status': 'ok'} if request.url.path == '/healthz' else payload)
    client = RiskServiceClient('http://synthetic-risk', transport=httpx.MockTransport(transport))
    try:
        result = await client.get_global_halt_diagnostics('synthetic-logical')
        assert result.daily_halt is halted and result.halt_active is halted
        assert result.triggers.drawdown is None
        assert result.thresholds.max_drawdown_ratio is None
        assert result.trigger_snapshot.triggers.drawdown is True
        assert result.settings_problem == payload['settings_problem']
    finally:
        await client.aclose()
