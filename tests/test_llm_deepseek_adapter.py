"""Official DeepSeek wire contract; no credentials or billable requests.

Contract: https://api-docs.deepseek.com/guides/thinking_mode/
"""
import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import (
    LlmProviderConfig, LlmService, _request_chat_completion,
    _build_chat_request_payload,
)


def config(**overrides):
    return LlmProviderConfig(**dict(dict(provider_id="deepseek", provider="deepseek",
        url="https://api.deepseek.com", model="deepseek-chat", stream=False,
        thinking="disabled", output_mode="json_object", max_output_tokens=4096,
        token="synthetic-test-secret"), **overrides))


def transport(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))


def service(cfg):
    async def refresh():
        pass
    return LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: cfg),
        template_store=SimpleNamespace(), log_store=SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["deepseek", "openai_compatible"])
@pytest.mark.parametrize("thinking", ["default", "enabled", "disabled"])
@pytest.mark.parametrize("stream", [False, True])
async def test_actual_dispatch_uses_chat_and_preserves_thinking(monkeypatch, provider, thinking, stream):
    calls = []
    def respond(request):
        calls.append(request)
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["stream"] is stream
        assert payload["max_tokens"] == 4096
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["model"] == "deepseek-chat"
        if thinking == "default":
            assert "thinking" not in payload
        else:
            assert payload["thinking"] == {"type": thinking}
        if stream:
            events = [
                {"choices": [{"delta": {"reasoning_content": "synthetic reasoning"}}]},
                {"choices": [{"delta": {"content": '{"reply":"ok"}'}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 3, "completion_tokens": 300, "total_tokens": 303}},
            ]
            return httpx.Response(200, text="".join("data: " + json.dumps(item) + "\n\n" for item in events) + "data: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '{"reply":"ok"}', "reasoning_content": "synthetic reasoning"},
            "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 300, "total_tokens": 303}})
    transport(monkeypatch, respond)
    result = await service(config(provider=provider, thinking=thinking, stream=stream)).test_prompt()
    assert result["ok"] and result["response"] == '{"reply":"ok"}' and len(calls) == 1
    assert result["token_usage"]["totalTokens"] == 303
    assert "synthetic-test-secret" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1", "/chat/completions", "/v1/chat/completions"])
async def test_explicit_chat_and_base_paths(monkeypatch, path):
    calls = []
    def respond(request):
        calls.append(request)
        expected = path if path.endswith("/chat/completions") else path + "/chat/completions"
        assert request.url.path == expected
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    transport(monkeypatch, respond)
    result = await _request_chat_completion(config=config(url="https://api.deepseek.com" + path), prompt="hi")
    assert str(result) == "ok" and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking,saved,expected", [
    ("default", None, 4096), ("enabled", None, 4096), ("enabled", 8192, 4096),
    ("enabled", 1, 1), ("default", 1, 1), ("disabled", 1, 1),
    ("enabled", 64, 64), ("enabled", 2048, 2048), ("disabled", 4096, 128),
])
async def test_probe_budget_is_visible_bounded_and_respects_saved_limit(monkeypatch, thinking, saved, expected):
    calls = []
    cfg = config(thinking=thinking, max_output_tokens=saved)
    def respond(request):
        calls.append(request)
        assert json.loads(request.content)["max_tokens"] == expected
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"probe":"ok"}'}, "finish_reason": "stop"}]})
    transport(monkeypatch, respond)
    result = await service(cfg).probe_capabilities(provider_id="deepseek")
    assert result["ok"] and len(calls) == 1
    assert result["requested"]["maxOutputTokens"] == expected
    assert result["requested"]["timeoutSeconds"] == 60
    assert cfg.max_output_tokens == saved
    assert "thinking" not in result["verified"]


@pytest.mark.asyncio
async def test_reasoning_budget_exhaustion_is_incomplete_not_credential_failure(monkeypatch):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": None,
            "reasoning_content": "only reasoning"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 64, "total_tokens": 67}})
    transport(monkeypatch, respond)
    result = await service(config(thinking="enabled", max_output_tokens=64)).probe_capabilities(provider_id="deepseek")
    assert not result["ok"] and not result["verified"] and len(calls) == 1
    assert "Output token limit reached" in result["message"]
    assert result["usage"]["counts"]["totalTokens"] == 67


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 429, 500])
async def test_provider_rejection_is_not_hidden_by_protocol_fallback(monkeypatch, status):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"code": "ModelNotFound",
            "message": "synthetic-test-secret https://private.example/?token=secret"}})
    transport(monkeypatch, respond)
    result = await service(config()).test_prompt()
    assert not result["ok"] and result["status_code"] == status and len(calls) == 1
    assert "synthetic-test-secret" not in json.dumps(result) and "private.example" not in json.dumps(result)


@pytest.mark.parametrize("host", ["api.deepseek.com.evil.test", "proxy.test"])
def test_model_or_provider_label_does_not_authorize_unknown_thinking_dialect(host):
    with pytest.raises(ValueError, match="supported provider adapter"):
        _build_chat_request_payload(config=config(url="https://" + host + "/v1"), prompt="hi", attachments=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", ["default", "enabled", "disabled"])
async def test_explicit_responses_is_rejected_with_supported_configuration(monkeypatch, thinking):
    transport(monkeypatch, lambda request: pytest.fail("unsupported explicit protocol must not dispatch"))
    result = await service(config(url="https://api.deepseek.com/v1/responses", thinking=thinking)).test_prompt()
    assert not result["ok"] and "DeepSeek adapter supports Chat Completions" in result["message"]
    assert "official base URL or /chat/completions endpoint" in result["message"]


@pytest.mark.asyncio
async def test_registry_changes_before_probe_dispatch_are_rejected(monkeypatch):
    from dataclasses import replace
    original = config()
    state = {"current": original, "refreshes": 0}
    async def refresh():
        state["refreshes"] += 1
        if state["refreshes"] > 1:
            state["current"] = replace(original, model="changed")
    svc = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: state["current"]),
        template_store=SimpleNamespace(), log_store=SimpleNamespace())
    transport(monkeypatch, lambda request: pytest.fail("stale settings must not dispatch"))
    result = await svc.probe_capabilities(provider_id="deepseek")
    assert not result["ok"] and "AI_PROVIDER_VERSION_CONFLICT" in result["message"]
