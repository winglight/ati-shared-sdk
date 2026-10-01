import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import LlmService, LlmProviderConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("vision,answer,passed", [(False, {"probe": "ok"}, True),
    (True, {"probe": "ok", "color": "red"}, True), (True, {"probe": "ok", "color": "blue"}, False)])
async def test_probe_validates_text_and_image_facts_without_leaking_credentials(monkeypatch, vision, answer, passed):
    config = LlmProviderConfig(provider="openai_compatible", url="https://open.bigmodel.cn/api/paas/v4",
        token="test-secret", stream=False, thinking="disabled", capability_group="vision" if vision else "text",
        output_mode="json_object", max_output_tokens=4096)
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}})
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    async def refresh(): pass
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: config),
        template_store=SimpleNamespace(), log_store=SimpleNamespace())
    result = await service.probe_capabilities(provider_id=config.provider_id)
    assert result["ok"] is passed and len(calls) == 1
    assert "test-secret" not in json.dumps(result)
    assert calls[0]["stream"] is False and calls[0]["max_tokens"] == 128
    assert calls[0]["thinking"] == {"type": "disabled"}
    assert result["usage"]["known"] and result["usage"]["counts"]["totalTokens"] == 7
    content = calls[0]["messages"][0]["content"]
    if vision: assert any(item["type"] == "image_url" for item in content)
    else: assert isinstance(content, str)
    if passed: assert ("vision" in result["verified"]) is vision


@pytest.mark.asyncio
async def test_probe_does_not_fallback_after_provider_changes(monkeypatch):
    from dataclasses import replace
    original = LlmProviderConfig(provider='openai', url='https://provider.test/v1')
    state = {'config': original}
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(request)
        state['config'] = replace(original, model='changed')
        return httpx.Response(404)
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    async def refresh(): pass
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: state['config']),
        template_store=SimpleNamespace(), log_store=SimpleNamespace())
    result = await service.probe_capabilities(provider_id=original.provider_id)
    assert not result['ok'] and 'AI_PROVIDER_VERSION_CONFLICT' in result['message']
    assert len(calls) == 1
