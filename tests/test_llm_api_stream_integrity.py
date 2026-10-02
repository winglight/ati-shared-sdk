import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import (
    LlmIncompleteResponseError, LlmProviderConfig, LlmPromptTemplate, LlmService,
    _normalize_token_usage, _request_chat_completion, _request_chat_completion_once, _request_openai_response_once,
)
from ati_shared_sdk.llm.governor import LlmRequestPermit


def event(value):
    return "data: " + json.dumps(value) + "\n\n"


CONTENT = event({"choices": [{"delta": {"content": '{"ok":true}'}}]})
USAGE = event({"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}})


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield (CONTENT + USAGE).encode()
        raise httpx.RemoteProtocolError("provider connection closed")


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["eof", "broken", "length", "filter", "error"])
async def test_valid_json_is_not_success_when_stream_is_incomplete(monkeypatch, ending):
    requests = []
    real_client = httpx.AsyncClient
    body = CONTENT + USAGE
    if ending in {"length", "filter"}:
        body += event({"choices": [{"delta": {}, "finish_reason": "length" if ending == "length" else "content_filter"}]}) + "data: [DONE]\n\n"
    if ending == "error":
        body += event({"error": {"message": "provider error"}}) + "data: [DONE]\n\n"

    def respond(request):
        if request.url.path.endswith('/responses'):
            return httpx.Response(404)
        requests.append(request)
        return httpx.Response(200, stream=BrokenStream(), headers={"content-type": "text/event-stream"}) if ending == "broken" else httpx.Response(200, text=body)

    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    with pytest.raises(LlmIncompleteResponseError) as failure:
        await _request_chat_completion(config=LlmProviderConfig(provider="openai_compatible", url="https://provider.test/v1"),
                                       prompt="JSON", max_attempts=3)
    assert len(requests) == 1
    assert failure.value.token_usage == {"promptTokens": 4, "completionTokens": 3, "totalTokens": 7}


@pytest.mark.asyncio
async def test_complete_stream_preserves_provider_receipt(monkeypatch):
    real_client = httpx.AsyncClient
    body = CONTENT + event({"choices": [{"delta": {}, "finish_reason": "stop"}]}) + USAGE + "data: [DONE]\n\n"
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)), **kwargs))
    result, usage = await _request_chat_completion_once(config=LlmProviderConfig(provider="openai_compatible", url="https://provider.test/v1"), prompt="JSON")
    assert result == '{"ok":true}' and usage["totalTokens"] == 7


@pytest.mark.parametrize("receipt,expected", [
    ({"promptTokens": 0, "completionTokens": 0, "totalTokens": 0}, {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0}),
    ({"promptTokens": 4}, None), ({"totalTokens": 4}, None),
    ({"promptTokens": 4, "completionTokens": 3, "totalTokens": 10}, None),
    ({"promptTokens": -1, "completionTokens": 3}, None),
    ({"promptTokens": True, "completionTokens": 3}, None),
    ({"promptTokens": 4, "completionTokens": 3}, {"promptTokens": 4, "completionTokens": 3, "totalTokens": 7}),
])
def test_missing_or_invalid_usage_is_not_synthetic_zero(receipt, expected):
    assert _normalize_token_usage(receipt) == expected


@pytest.mark.asyncio
async def test_run_marks_estimate_as_unknown_and_provider_zero_as_known(monkeypatch):
    config = LlmProviderConfig(provider="openai_compatible", url="https://provider.test/v1")
    async def refresh(): pass
    store = SimpleNamespace(refresh=refresh, get_config=lambda: config)
    template = LlmPromptTemplate("probe", "probe", "Probe", "JSON")
    service = LlmService(config_store=store,
        template_store=SimpleNamespace(refresh=refresh, find_template=lambda *args, **kwargs: template),
        log_store=SimpleNamespace(log_request=lambda **kwargs: "log"))
    receipt = None
    async def complete(**kwargs): return '{"ok":true}', receipt
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", complete)
    result = await service.run(module="probe", variables={})
    assert result.ok and result.token_usage["source"] == "estimate" and result.token_usage["known"] is False
    receipt = {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0}
    result = await service.run(module="probe", variables={})
    assert result.ok and result.token_usage["source"] == "provider" and result.token_usage["known"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["response.completed", "response.incomplete", "response.failed", "eof"])
async def test_responses_honors_stream_and_requires_completion(monkeypatch, terminal):
    real_client = httpx.AsyncClient
    document = {"id": "resp-probe", "status": terminal.removeprefix("response."),
        "output_text": '{"ok":true}', "usage": {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7}}
    body = event({"type": "response.output_text.delta", "delta": '{"ok":true}'})
    if terminal != "eof": body += event({"type": terminal, "response": document})
    calls = []
    def respond(request):
        calls.append(json.loads(request.content)); return httpx.Response(200, text=body)
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    config = LlmProviderConfig(provider="openai", url="https://provider.test/v1", stream=True)
    if terminal == "response.completed":
        text, usage, response_id = await _request_openai_response_once(config=config, prompt="JSON")
        assert text == '{"ok":true}' and usage["totalTokens"] == 7 and response_id == "resp-probe"
    else:
        with pytest.raises(LlmIncompleteResponseError):
            await _request_openai_response_once(config=config, prompt="JSON")
    assert calls[0]["stream"] is True and len(calls) == 1


@pytest.mark.asyncio
async def test_glm_uses_chat_parameters_without_responses_probe(monkeypatch):
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}]})
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    config = LlmProviderConfig(provider="openai_compatible", url="https://open.bigmodel.cn/api/paas/v4",
        model="glm-4.7-flash", stream=False, thinking="disabled", max_output_tokens=256)
    result = await _request_chat_completion(config=config, prompt="JSON")
    assert result == '{"ok":true}' and len(calls) == 1
    assert calls[0].url.path.endswith("/chat/completions")
    payload = json.loads(calls[0].content)
    assert payload["thinking"] == {"type": "disabled"} and payload["max_tokens"] == 256 and payload["stream"] is False
    assert calls[0].headers["accept"] == "application/json"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_chat_negotiates_the_configured_response_format(monkeypatch, stream):
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(request)
        expected = "text/event-stream" if stream else "application/json"
        if request.headers["accept"] != expected:
            return httpx.Response(406)
        if stream:
            body = CONTENT + USAGE + event({"choices": [{"delta": {}, "finish_reason": "stop"}]}) + "data: [DONE]\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}})
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    result, usage = await _request_chat_completion_once(config=LlmProviderConfig(provider="openai_compatible",
        url="https://open.bigmodel.cn/api/paas/v4", model="glm-4.7-flash", stream=stream), prompt="JSON")
    assert result == '{"ok":true}' and usage["totalTokens"] == 7 and len(calls) == 1


@pytest.mark.asyncio
async def test_cancel_closes_http_releases_permit_and_records_unknown_usage(monkeypatch):
    real_client = httpx.AsyncClient
    started = asyncio.Event()
    closed = []
    class WaitingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield CONTENT.encode(); started.set(); await asyncio.Future()
        async def aclose(self): closed.append(True)
    calls, released, logs = [], [], []
    def respond(request):
        calls.append(request); return httpx.Response(200, stream=WaitingStream())
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    config = LlmProviderConfig(provider="openai_compatible", url="https://open.bigmodel.cn/api/paas/v4")
    async def refresh(): pass
    async def acquire(**kwargs): return LlmRequestPermit(config.provider_id, "permit", "account", 0)
    async def release(permit, **kwargs): released.append(kwargs["outcome"])
    template = LlmPromptTemplate("probe", "probe", "Probe", "JSON")
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: config),
        template_store=SimpleNamespace(refresh=refresh, find_template=lambda *args: template),
        log_store=SimpleNamespace(log_request=lambda **kwargs: logs.append(kwargs)),
        request_governor=SimpleNamespace(acquire=acquire, release=release))
    task = asyncio.create_task(service.run(module="probe", variables={}, max_attempts=3))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert closed and released == ["canceled"] and len(calls) == 1
    assert logs[-1]["error"] == "AI_REQUEST_CANCELLED" and logs[-1]["token_usage"] == {"known": False, "source": "unknown"}


@pytest.mark.asyncio
@pytest.mark.parametrize('ending', ['eof', 'done', 'failed', 'missing_chunks', 'completed_entity'])
async def test_local_stream_requires_complete_terminal_and_all_content_chunks(monkeypatch, ending):
    real_client = httpx.AsyncClient
    body = CONTENT + USAGE
    if ending == 'done': body += '{"done":true}\n'
    if ending == 'failed': body += '{"done":true,"error":"provider failed"}\n'
    if ending == 'completed_entity': body = '{"status":"completed","content":"{\\"ok\\":true}"}\n'
    if ending == 'missing_chunks':
        body += json.dumps({'event':'full_content_chunk', 'contentEncoding':'gzip+base64',
            'chunkIndex':0, 'chunkCount':2, 'contentChunk':'partial'}) + '\n{"done":true}\n'
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)), **kwargs))
    config = LlmProviderConfig(provider='web-ai', url='https://local.test/chat')
    if ending in {'done', 'completed_entity'}:
        result = await _request_chat_completion(config=config, prompt='JSON')
        assert json.loads(result) == {'ok': True}
    else:
        with pytest.raises(LlmIncompleteResponseError):
            await _request_chat_completion(config=config, prompt='JSON', max_attempts=3)


@pytest.mark.asyncio
@pytest.mark.parametrize('continuation', [False, True])
async def test_protocol_fallback_checks_dispatch_guard_before_next_http(monkeypatch, continuation):
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(404)
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    async def changed():
        raise ValueError('AI_PROVIDER_CHANGED_RETRY_REQUIRED')
    with pytest.raises(ValueError, match='AI_PROVIDER_CHANGED'):
        await _request_chat_completion(config=LlmProviderConfig(provider='openai', url='https://provider.test/v1'),
            prompt='JSON', dispatch_guard=changed, reuse_session=continuation,
            continuation={'responseId':'old'} if continuation else None)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_run_stops_protocol_fallback_when_config_changes_even_before_routing_enabled(monkeypatch):
    from dataclasses import replace
    original = LlmProviderConfig(provider='openai', url='https://provider.test/v1')
    state = {'config': original}
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(request)
        state['config'] = replace(original, token='rotated')
        return httpx.Response(404)
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    async def refresh(): pass
    template = LlmPromptTemplate('probe', 'probe', 'Probe', 'JSON')
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: state['config']),
        template_store=SimpleNamespace(refresh=refresh, find_template=lambda *args, **kwargs: template),
        log_store=SimpleNamespace(log_request=lambda **kwargs: 'log'))
    result = await service.run(module='probe', variables={}, max_attempts=3)
    assert not result.ok and 'AI_PROVIDER_CHANGED_RETRY_REQUIRED' in result.error
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['membership', 'policy'])
async def test_protocol_fallback_rechecks_current_subject_and_policy(monkeypatch, change):
    from dataclasses import replace
    from ati_shared_sdk.llm.policies import LlmAiPolicy, LlmRoutingSubject
    paid = LlmProviderConfig(provider_id='paid', provider='openai', url='https://provider.test/v1', level='L2')
    free = replace(paid, provider_id='free', level='L1')
    state = {'policy': LlmAiPolicy(routing_enabled=True, free_members_l1_only=True), 'trial': False}
    real_client = httpx.AsyncClient
    calls = []
    def respond(request):
        calls.append(request)
        if change == 'membership': state['trial'] = True
        else: state['policy'] = replace(state['policy'], version=2)
        return httpx.Response(404)
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    async def refresh(): pass
    async def subject():
        return LlmRoutingSubject('tenant', 'user', 'pro', is_trial=state['trial'])
    template = LlmPromptTemplate('probe', 'strategy.workflow.generate', 'Probe', 'JSON',
        scene_id='strategy.generate', stage_id='generate')
    service = LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: paid,
        list_providers=lambda: [paid, free], get_ai_policy=lambda: state['policy']),
        template_store=SimpleNamespace(refresh=refresh, find_template=lambda *args, **kwargs: template),
        log_store=SimpleNamespace(log_request=lambda **kwargs: 'log'))
    result = await service.run(module='strategy.workflow.generate', variables={},
        max_attempts=3, routing_subject_resolver=subject)
    assert not result.ok
    assert ('AI_MEMBERSHIP_CHANGED' if change == 'membership' else 'AI_POLICY_CHANGED') in result.error
    assert len(calls) == 1
