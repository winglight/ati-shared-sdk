"""Empty response regressions without real provider calls or paid retries."""

import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.governor import LlmRequestPermit
from ati_shared_sdk.llm.service import (
    LlmFailoverPolicy,
    LlmIncompleteResponseError,
    LlmPromptTemplate,
    LlmProviderConfig,
    LlmService,
    _request_chat_completion,
)


USAGE = {"promptTokens": 4, "completionTokens": 3, "totalTokens": 7}
PROVIDER_USAGE = {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7}


def event(value):
    return "data: " + json.dumps(value) + "\n\n"


def mock_http(monkeypatch, response):
    real_client = httpx.AsyncClient
    calls = []

    def respond(request):
        calls.append(request)
        return response

    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs:
        real_client(transport=httpx.MockTransport(respond), **kwargs))
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [
    [],
    [{"type": "reasoning", "id": "reasoning-fixture", "summary": []}],
    [{"type": "message", "role": "assistant", "content": []}],
])
async def test_completed_responses_retains_received_text_with_metadata_only_output(monkeypatch, output):
    document = {"id": "response-fixture", "status": "completed", "output": output,
                "usage": PROVIDER_USAGE}
    body = event({"type": "response.output_text.delta", "delta": '{"ok":'})
    body += event({"type": "response.output_text.delta", "delta": 'true}'})
    body += event({"type": "response.completed", "response": document})
    calls = mock_http(monkeypatch, httpx.Response(200, text=body))
    result = await _request_chat_completion(config=LlmProviderConfig(
        provider="openai", url="https://provider.test/v1"), prompt="JSON", max_attempts=3)
    assert result == '{"ok":true}'
    assert result.token_usage == USAGE
    assert result.response_id == "response-fixture"
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("final_text", ["top_level", "content"])
async def test_completed_responses_final_text_is_authoritative_not_concatenated(monkeypatch, final_text):
    document = {"id": "response-fixture", "status": "completed", "usage": PROVIDER_USAGE}
    if final_text == "top_level":
        document["output_text"] = '{"final":true}'
    else:
        document["output"] = [{"type": "message", "content": [
            {"type": "output_text", "text": '{"final":true}'}]}]
    body = event({"type": "response.output_text.delta", "delta": '{"partial":true}'})
    body += event({"type": "response.completed", "response": document})
    calls = mock_http(monkeypatch, httpx.Response(200, text=body))
    result = await _request_chat_completion(config=LlmProviderConfig(
        provider="openai", url="https://provider.test/v1"), prompt="JSON")
    assert result == '{"final":true}'
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["responses_stream", "responses_json", "chat_json", "web_stream"])
async def test_genuinely_empty_response_keeps_receipt_and_never_replays(monkeypatch, protocol):
    config = LlmProviderConfig(provider="openai", url="https://provider.test/v1",
                               stream=protocol.endswith("stream"))
    document = {"id": "empty-fixture", "status": "completed", "output": [],
                "usage": PROVIDER_USAGE}
    if protocol == "responses_stream":
        response = httpx.Response(200, text=event({"type": "response.completed", "response": document}))
    elif protocol == "responses_json":
        response = httpx.Response(200, json=document)
    elif protocol == "chat_json":
        config = LlmProviderConfig(provider="openai_compatible", url="https://open.bigmodel.cn/api/paas/v4", stream=False)
        response = httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
            "usage": PROVIDER_USAGE})
    else:
        config = LlmProviderConfig(provider="web-ai", url="https://provider.test/chat")
        response = httpx.Response(200, text=event({"usage": PROVIDER_USAGE, "choices": []}) + '{"done":true}\n')
    calls = mock_http(monkeypatch, response)
    with pytest.raises(LlmIncompleteResponseError, match="No response found") as failure:
        await _request_chat_completion(config=config, prompt="JSON", max_attempts=3)
    assert failure.value.token_usage == USAGE
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "  \n", "No response found", " no RESPONSE found "])
@pytest.mark.parametrize("receipt", [None, USAGE])
async def test_service_rejects_empty_completion_before_success_and_keeps_no_failover(monkeypatch, text, receipt):
    primary = LlmProviderConfig(provider_id="primary", provider="web-ai", url="https://primary.test/chat")
    secondary = LlmProviderConfig(provider_id="secondary", provider="web-ai", url="https://secondary.test/chat")
    calls, released, successes, logs = [], [], [], []

    async def refresh():
        pass

    async def complete(**kwargs):
        calls.append(kwargs["config"].provider_id)
        return text, receipt

    async def acquire(**kwargs):
        return LlmRequestPermit(primary.provider_id, "permit", "account", 0)

    async def release(permit, **kwargs):
        released.append(kwargs["outcome"])

    template = LlmPromptTemplate("probe", "probe", "Probe", "JSON")
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: primary,
        list_providers=lambda: [primary, secondary], get_active_provider_id=lambda: "primary",
        get_failover_policy=lambda: LlmFailoverPolicy(enabled=True)),
        template_store=SimpleNamespace(refresh=refresh, find_template=lambda *args: template),
        log_store=SimpleNamespace(log_request=lambda **kwargs: logs.append(kwargs)),
        request_governor=SimpleNamespace(acquire=acquire, release=release))
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", complete)
    monkeypatch.setattr(service, "_mark_provider_success", successes.append)
    result = await service.run(module="probe", variables={}, max_attempts=3)
    assert not result.ok and "No response found" in result.error
    assert calls == ["primary"]
    assert successes == []
    assert released == ["incomplete_response"]
    attempt = result.request_payload["providerAttempts"][0]
    assert attempt["ok"] is False and attempt["reason"] == "incomplete_response"
    assert result.token_usage["known"] is (receipt is not None)
    assert result.continuation["responseId"] is None
    assert service._web_ai_continuation_key is None
    if receipt is not None:
        assert all(result.token_usage[key] == value for key, value in receipt.items())
    assert logs[-1]["error"] == result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["response.failed", "response.incomplete", "eof", "refusal"])
async def test_received_deltas_never_override_failed_or_refused_response(monkeypatch, terminal):
    body = event({"type": "response.output_text.delta", "delta": '{"ok":true}'})
    document = {"status": "completed", "output": [{"type": "reasoning", "summary": []}],
                "usage": PROVIDER_USAGE}
    if terminal == "refusal":
        document["output"] = [{"type": "message", "content": [{"type": "refusal", "refusal": "declined"}]}]
        body += event({"type": "response.completed", "response": document})
    elif terminal != "eof":
        document["status"] = terminal.removeprefix("response.")
        body += event({"type": terminal, "response": document})
    calls = mock_http(monkeypatch, httpx.Response(200, text=body))
    with pytest.raises(LlmIncompleteResponseError):
        await _request_chat_completion(config=LlmProviderConfig(
            provider="openai", url="https://provider.test/v1"), prompt="JSON", max_attempts=3)
    assert len(calls) == 1
