"""Qwen's wire contract is tested without credentials or billable requests."""
import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import (
    LlmProviderConfig, LlmService, _request_chat_completion,
    _build_chat_request_payload, _classify_llm_failure,
)

BASE = 'https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1'


def config(**kwargs):
    return LlmProviderConfig(**dict(dict(provider_id='qwen', provider='openai_compatible',
        url=BASE, model='qwen3.7-flash', stream=False, thinking='disabled',
        output_mode='json_object', max_output_tokens=4096, token='fixture-secret'), **kwargs))


def transport(monkeypatch, handler):
    real_client = httpx.AsyncClient
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient',
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))


def service(cfg):
    async def refresh(): pass
    return LlmService(config_store=SimpleNamespace(refresh=refresh, get_config=lambda: cfg),
        template_store=SimpleNamespace(), log_store=SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize('model', ['qwen3.7-flash', 'qwen3.8-flash'])
@pytest.mark.parametrize('thinking,flag', [('default', None), ('enabled', True), ('disabled', False)])
async def test_saved_qwen_json_config_reaches_chat_without_losing_thinking(monkeypatch, model, thinking, flag):
    calls = []
    def respond(request):
        payload = json.loads(request.content); calls.append(request)
        assert request.url.path == '/compatible-mode/v1/chat/completions'
        assert payload['response_format'] == {'type': 'json_object'}
        assert payload['model'] == model and payload['max_tokens'] == 4096
        assert 'json' in payload['messages'][0]['content'].lower()
        assert payload['stream'] is False
        assert 'thinking' not in payload
        if flag is None: assert 'enable_thinking' not in payload
        else: assert payload['enable_thinking'] is flag
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"reply":"ok"}'}, 'finish_reason': 'stop'}]})
    transport(monkeypatch, respond)
    result = await service(config(model=model, thinking=thinking)).test_prompt()
    assert result['ok'] and len(calls) == 1
    assert 'fixture-secret' not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize('thinking,flag', [('enabled', True), ('disabled', False), ('default', None)])
@pytest.mark.parametrize('stream', [False, True])
async def test_qwen_responses_text_preserves_config(monkeypatch, thinking, flag, stream):
    calls = []
    document = {'id': 'response-fixture', 'status': 'completed', 'output_text': 'ok'}
    def respond(request):
        calls.append(request); payload = json.loads(request.content)
        assert request.url.path.endswith('/responses')
        if flag is None: assert 'enable_thinking' not in payload
        else: assert payload['enable_thinking'] is flag
        assert payload['stream'] is stream
        if stream:
            return httpx.Response(200, text='data: ' + json.dumps({'type': 'response.completed', 'response': document}) + '\n\n', headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json=document)
    transport(monkeypatch, respond)
    answer = await _request_chat_completion(config=config(output_mode='text', thinking=thinking, stream=stream), prompt='hi')
    assert str(answer) == 'ok' and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('status,code', [(400, 'Arrearage'), (402, 'insufficient_quota'),
    (401, 'InvalidApiKey'), (403, 'AccessDenied'), (429, 'Throttling'), (400, 'InvalidParameter')])
async def test_connection_never_turns_provider_rejection_into_success(monkeypatch, status, code):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status, json={'error': {'code': code, 'message': 'Do not echo fixture-secret or https://private.example/?token=secret'}})
    transport(monkeypatch, respond)
    # Responses keeps HTTP status errors intact; Chat 429 has its existing typed rate limit.
    result = await service(config(output_mode='text')).test_prompt()
    assert not result['ok'] and result['status_code'] == status and len(calls) == 1
    assert code in result['message'] and 'unsupported' not in result['message']
    assert 'fixture-secret' not in json.dumps(result) and 'private.example' not in json.dumps(result)
    if code in {'Arrearage', 'insufficient_quota'}: assert 'balance or quota' in result['message']


@pytest.mark.asyncio
async def test_chat_balance_error_body_is_read_and_classified(monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(400, json={'error': {'code': 'Arrearage', 'message': 'balance blocked'}}))
    result = await service(config()).test_prompt()
    assert not result['ok'] and result['status_code'] == 400
    assert 'Arrearage' in result['message'] and 'balance or quota' in result['message']


@pytest.mark.asyncio
async def test_probe_still_fails_on_balance_and_does_not_verify_reasoning(monkeypatch):
    transport(monkeypatch, lambda request: httpx.Response(400, json={'code': 'Arrearage', 'message': 'fixture-secret'}))
    result = await service(config()).probe_capabilities(provider_id='qwen')
    assert not result['ok'] and not result['verified'] and not result['usage']['known']
    assert result['status_code'] == 400 and 'Arrearage' in result['message']
    assert 'fixture-secret' not in json.dumps(result)


@pytest.mark.asyncio
async def test_explicit_responses_cannot_silently_drop_json_requirement(monkeypatch):
    transport(monkeypatch, lambda request: pytest.fail('invalid capability should not dispatch'))
    result = await service(config(url=BASE + '/responses')).test_prompt()
    assert not result['ok'] and 'structured output requires the Chat Completions adapter' in result['message']


@pytest.mark.asyncio
async def test_explicit_chat_endpoint_is_respected(monkeypatch):
    def respond(request):
        assert request.url.path.endswith('/chat/completions')
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]})
    transport(monkeypatch, respond)
    assert str(await _request_chat_completion(config=config(url=BASE + '/chat/completions', output_mode='text'), prompt='hi')) == 'ok'


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix', ['', '/responses'])
async def test_qwen_responses_model_404_does_not_replay_on_chat(monkeypatch, suffix):
    paths = []
    def respond(request):
        paths.append(request.url.path)
        assert json.loads(request.content)['enable_thinking'] is True
        return httpx.Response(404, json={'error': {'code': 'ModelNotFound'}})
    transport(monkeypatch, respond)
    with pytest.raises(httpx.HTTPStatusError):
        await _request_chat_completion(config=config(url=BASE + suffix, output_mode='text', thinking='enabled'), prompt='hi')
    assert paths == ['/compatible-mode/v1/responses']


@pytest.mark.parametrize('url', ['https://dashscope.aliyuncs.com.evil.test/compatible-mode/v1', 'https://proxy.test/v1'])
def test_qwen_model_name_does_not_enable_unknown_adapter(url):
    with pytest.raises(ValueError, match='supported provider adapter'):
        _build_chat_request_payload(config=config(url=url), prompt='hi', attachments=[])


def test_glm_mapping_unchanged():
    payload = _build_chat_request_payload(config=config(url='https://open.bigmodel.cn/api/paas/v4', model='glm-4.5'), prompt='hi', attachments=[])
    assert payload['thinking'] == {'type': 'disabled'} and 'enable_thinking' not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize('status,body', [
    (429, {'error': {'code': 'Throttling', 'message': 'fixture-secret https://private.example/?token=other-secret'}}),
    (503, {'error_code': 'AI_PROVIDER_SUSPENDED', 'detail': 'fixture-secret https://private.example/?token=other-secret'}),
])
async def test_chat_typed_errors_do_not_echo_provider_body(monkeypatch, status, body):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(status, json=body)
    transport(monkeypatch, respond)
    result = await service(config()).test_prompt()
    assert not result['ok'] and result['status_code'] == status and len(calls) == 1
    assert all(secret not in json.dumps(result) for secret in ['fixture-secret', 'private.example', 'other-secret'])


@pytest.mark.asyncio
@pytest.mark.parametrize('output_mode', ['text', 'json_object'])
@pytest.mark.parametrize('error_type', [httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_partial_stream_never_replays_generation(monkeypatch, output_mode, error_type):
    from ati_shared_sdk.llm.service import LlmIncompleteResponseError
    calls = []
    class PartialStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if output_mode == 'text':
                event = {'type': 'response.output_text.delta', 'delta': 'partial',
                    'response': {'usage': {'input_tokens': 5, 'output_tokens': 1, 'total_tokens': 6}}}
            else:
                event = {'choices': [{'delta': {'content': 'partial'}}],
                    'usage': {'prompt_tokens': 5, 'completion_tokens': 1, 'total_tokens': 6}}
            yield ('data: ' + json.dumps(event) + '\n\n').encode()
            raise error_type('interrupted stream')
    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=PartialStream(), headers={'content-type': 'text/event-stream'})
    transport(monkeypatch, respond)
    with pytest.raises(LlmIncompleteResponseError) as caught:
        await _request_chat_completion(config=config(output_mode=output_mode, stream=True),
            prompt='Return JSON', max_attempts=2)
    assert len(calls) == 1
    assert caught.value.token_usage['totalTokens'] == 6


@pytest.mark.asyncio
@pytest.mark.parametrize('output_mode', ['text', 'json_object'])
@pytest.mark.parametrize('error_type', [httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_nonstream_read_failure_has_unknown_outcome_and_no_replay(monkeypatch, output_mode, error_type):
    from ati_shared_sdk.llm.service import LlmIncompleteResponseError
    calls = []
    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"output_text":"partial'
            raise error_type('body interrupted')
    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=BrokenBody())
    transport(monkeypatch, respond)
    with pytest.raises(LlmIncompleteResponseError):
        await _request_chat_completion(config=config(output_mode=output_mode), prompt='JSON', max_attempts=2)
    assert len(calls) == 1
