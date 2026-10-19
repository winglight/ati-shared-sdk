import json

import httpx
import pytest

from ati_shared_sdk.llm.service import LlmProviderConfig, _request_chat_completion


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/inference/openai/v1/chat/completions"])
@pytest.mark.parametrize("stream", [False, True])
async def test_selected_explicit_opencode_chat_protocol_is_respected(monkeypatch, path, stream):
    calls = []
    def respond(request):
        calls.append(request)
        assert request.url.path == path
        payload = json.loads(request.content)
        assert payload["model"] == "big-pickle" and payload["stream"] is stream
        assert "thinking" not in payload
        content = {"choices": [{"message": {"content": "ok"}, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text="data: " + json.dumps(content) + "\n\ndata: [DONE]\n\n") if stream else httpx.Response(200, json=content)
    client = httpx.AsyncClient
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    cfg = LlmProviderConfig(provider="openai_compatible", url="https://opencode.ai" + path,
        model="big-pickle", stream=stream, thinking="default")
    assert str(await _request_chat_completion(config=cfg, prompt="hello")) == "ok" and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 404])
async def test_opencode_error_is_not_replayed_on_another_protocol(monkeypatch, status):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"code": "model_not_found"}})
    client = httpx.AsyncClient
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    cfg = LlmProviderConfig(provider="openai_compatible",
        url="https://opencode.ai/inference/openai/v1/chat/completions", model="big-pickle", stream=False)
    with pytest.raises(httpx.HTTPStatusError):
        await _request_chat_completion(config=cfg, prompt="hello")
    assert len(calls) == 1


@pytest.mark.parametrize("provider,url", [
    ("anthropic", "https://opencode.ai/inference/openai/v1/chat/completions"),
    ("other", "https://opencode.ai/inference/openai/v1/chat/completions"),
    ("openai_compatible", "http://opencode.ai/inference/openai/v1/chat/completions"),
    ("openai_compatible", "https://opencode.ai.example.com/inference/openai/v1/chat/completions"),
    ("openai_compatible", "https://example.com/inference/openai/v1/chat/completions"),
    ("openai_compatible", "https://opencode.ai/inference/openai/v1/responses"),
    ("openai_compatible", "https://opencode.ai/other/chat/completions"),
])
def test_opencode_adapter_requires_compatible_provider_exact_https_host_and_path(provider, url):
    from ati_shared_sdk.llm.service import _uses_chat_completion_adapter
    assert _uses_chat_completion_adapter(LlmProviderConfig(provider=provider, url=url, model="big-pickle")) is False
