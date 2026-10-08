"""Pinned prepaid calls use the actual wire envelope and a single provider attempt."""
import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm import LlmExecutionBudget, llm_execution_budget
from ati_shared_sdk.llm.execution_budget import current_execution_budget
from ati_shared_sdk.llm.service import LlmFailoverPolicy, LlmPromptTemplate, LlmProviderConfig, LlmService


@pytest.mark.asyncio
async def test_prepaid_pinned_invocation_bounds_wire_and_cannot_retry_or_failover(monkeypatch):
    configs = [LlmProviderConfig(provider_id=name, provider="openai_compatible", model="synthetic-model",
        url="https://" + name + ".test/v1", stream=False) for name in ("pinned", "another")]
    async def refresh(): pass
    template = LlmPromptTemplate("options-test", "studio_options_recommendation", "Synthetic test", "{packet}")
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: configs[1], list_providers=lambda: configs,
        get_failover_policy=lambda: LlmFailoverPolicy(enabled=False)),
        template_store=SimpleNamespace(refresh=refresh, find_template=lambda *args, **kwargs: template),
        log_store=SimpleNamespace(log_request=lambda **kwargs: "synthetic-log"))
    calls, failing = [], False
    real_client = httpx.AsyncClient
    def provider(request):
        nonlocal failing
        body = json.loads(request.content)
        calls.append((request.url.host, body))
        if failing:
            return httpx.Response(503)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"recommendations":[]}'}, "finish_reason": "stop"}],
            "status": "completed", "output_text": '{"recommendations":[]}',
            "usage": {"input_tokens": 100, "output_tokens": 100, "total_tokens": 200}})
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs))
    with llm_execution_budget(LlmExecutionBudget("pinned", "synthetic-model", 2000)):
        result = await service.run(module=template.module, variables={"packet": "Synthetic frozen evidence"}, max_attempts=3)
    assert result.ok and result.provider_id == "pinned" and result.token_usage["known"]
    host, payload = calls[0]
    output = payload.get("max_output_tokens", payload.get("max_tokens"))
    assert host == "pinned.test" and output > 0
    size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
    assert size + output <= 2000
    assert current_execution_budget() is None
    calls.clear()
    failing = True
    with llm_execution_budget(LlmExecutionBudget("pinned", "synthetic-model", 2000)):
        failed = await service.run(module=template.module, variables={"packet": "synthetic"}, max_attempts=3, max_providers=2)
    assert not failed.ok and len(calls) == 1 and calls[0][0] == "pinned.test"
    calls.clear()
    with llm_execution_budget(LlmExecutionBudget("pinned", "changed-model", 2000)):
        changed = await service.run(module=template.module, variables={"packet": "synthetic"})
    assert not changed.ok and calls == []
    # Fresh service avoids the preceding transport failure's circuit state.
    service._provider_states.clear()
    with llm_execution_budget(LlmExecutionBudget("pinned", "synthetic-model", 10)) as overflow_call:
        overflow = await service.run(module=template.module, variables={"packet": "Too large for this admitted envelope"})
    assert not overflow.ok and calls == [] and overflow_call.dispatch_count == 0
