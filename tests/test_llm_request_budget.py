import json
import pytest
from ati_shared_sdk.llm.request_budget import validate_request_budget
from ati_shared_sdk.llm.service import LlmProviderConfig, _build_chat_request_payload, _request_openai_response_once


def test_complete_prompt_and_attachments_have_one_byte_budget(monkeypatch):
    monkeypatch.setenv('AI_REQUEST_MAX_BYTES', '200')
    config = LlmProviderConfig(provider='openai_compatible', url='http://model.test/v1')
    assert _build_chat_request_payload(config=config, prompt='small', attachments=[])
    with pytest.raises(ValueError, match='BYTE_BUDGET_EXCEEDED'):
        _build_chat_request_payload(config=config, prompt='small', attachments=[{'name': 'scope.json', 'data': 'data:text/plain,' + 'x' * 200}])
    with pytest.raises(ValueError, match='BYTE_BUDGET_EXCEEDED'):
        _build_chat_request_payload(config=LlmProviderConfig(), prompt='small', attachments=[{'name': 'scope.json', 'data': 'data:text/plain,' + 'x' * 200}])


def test_context_limit_reserves_output_and_counts_utf8(monkeypatch):
    monkeypatch.setenv('AI_MODEL_CONTEXT_WINDOWS', '{"qa":100}')
    with pytest.raises(ValueError, match='OUTPUT_BUDGET_REQUIRED'):
        validate_request_budget({'prompt': '测试'}, model='qa', output_tokens=None)
    result = validate_request_budget({'prompt': '测试'}, model='qa', output_tokens=10)
    assert result['serializedBytes'] == len(json.dumps({'prompt': '测试'}, ensure_ascii=False, separators=(',', ':')).encode())
    with pytest.raises(ValueError, match='CONTEXT_BUDGET_EXCEEDED'):
        validate_request_budget({'prompt': 'x' * 60}, model='qa', output_tokens=30)


@pytest.mark.asyncio
async def test_responses_rejects_oversized_attachments_before_http(monkeypatch):
    monkeypatch.setenv('AI_REQUEST_MAX_BYTES', '50')
    def no_http(*args, **kwargs):
        raise AssertionError('Oversized request must not open HTTP client')
    monkeypatch.setattr('ati_shared_sdk.llm.service.httpx.AsyncClient', no_http)
    with pytest.raises(ValueError, match='BYTE_BUDGET_EXCEEDED'):
        await _request_openai_response_once(config=LlmProviderConfig(url='http://model.test/v1'), prompt='x' * 60)


def test_native_history_cannot_claim_a_bounded_context(monkeypatch):
    monkeypatch.setenv('AI_MODEL_CONTEXT_WINDOWS', '{"qa":1000}')
    with pytest.raises(ValueError, match='HISTORY_UNBOUNDED'):
        validate_request_budget({'previous_response_id':'previous'}, model='qa', output_tokens=10)


@pytest.mark.parametrize('shape', ['responses', 'chat', 'local'])
def test_image_budget_keeps_text_budget_and_requires_explicit_visual_context_bound(monkeypatch, shape):
    monkeypatch.setenv('AI_REQUEST_MAX_BYTES', '300')
    monkeypatch.setenv('AI_IMAGE_REQUEST_MAX_BYTES', '2000')
    monkeypatch.setenv('AI_MODEL_CONTEXT_WINDOWS', '{}')
    monkeypatch.setenv('AI_MODEL_IMAGE_TOKEN_UPPER_BOUNDS', '{}')
    url = 'data:image/png;base64,' + 'a' * 500
    image = {
        'responses': {'type': 'input_image', 'image_url': url},
        'chat': {'type': 'image_url', 'image_url': {'url': url}},
        'local': {'name': 'input.png', 'mime_type': 'image/png', 'data': url},
    }[shape]
    payload = {'input': [{'role': 'user', 'content': [image]}]}
    result = validate_request_budget(payload, model='vision', output_tokens=10)
    assert result['serializedBytes'] > 300 and result['inputTokenUpperBound'] is None
    with pytest.raises(ValueError, match='BYTE_BUDGET_EXCEEDED'):
        validate_request_budget({**payload, 'text': 'a' * 300}, model='vision', output_tokens=10)
    monkeypatch.setenv('AI_MODEL_CONTEXT_WINDOWS', '{"vision": 500}')
    with pytest.raises(ValueError, match='AI_IMAGE_CONTEXT_BUDGET_REQUIRED'):
        validate_request_budget(payload, model='vision', output_tokens=10)
    monkeypatch.setenv('AI_MODEL_IMAGE_TOKEN_UPPER_BOUNDS', '{"vision": 50}')
    assert validate_request_budget(payload, model='vision', output_tokens=10)['inputTokenUpperBound'] < 500
    monkeypatch.setenv('AI_MODEL_IMAGE_TOKEN_UPPER_BOUNDS', '{"vision": 500}')
    with pytest.raises(ValueError, match='CONTEXT_BUDGET_EXCEEDED'):
        validate_request_budget(payload, model='vision', output_tokens=10)
