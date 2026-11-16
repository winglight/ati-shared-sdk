from pydantic import ValidationError
import pytest
from ati_shared_sdk.common.orders import OrderSource
from ati_shared_sdk.common.schemas import OrderIntent

def test_agent_order_keeps_agent_run_without_a_system_strategy():
 wire=dict(intentId='agent-order-run',symbol='QQQ',side='buy',quantity=1,orderType='limit',limitPrice=1,ts='2026-11-16T00:00:00Z',source='agent',trace=dict(runId='agent-owned-run'))
 value=OrderIntent.model_validate(wire)
 assert value.source==OrderSource.AGENT and value.trace.strategy_id is None
 with pytest.raises(ValidationError):OrderIntent.model_validate({**wire,'trace':dict(strategyId='system-strategy')})
 with pytest.raises(ValidationError):OrderIntent.model_validate({**wire,'metadata':dict(deploymentId=1)})
