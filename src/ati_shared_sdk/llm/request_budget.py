"""Pre-dispatch limits for the complete serialized provider request."""
import json
import os
from typing import Any, Mapping


def _text_request(payload):
    """Separate native image data from text without granting extra text capacity."""
    count = 0
    def visit(value):
        nonlocal count
        if isinstance(value, Mapping):
            image_key = None
            if value.get('type') == 'input_image':
                image_key = 'image_url'
            elif value.get('type') == 'image_url' and isinstance(value.get('image_url'), Mapping):
                url = value['image_url'].get('url')
                if isinstance(url, str) and url.startswith('data:image/'):
                    count += 1
                    return {**value, 'image_url': {**value['image_url'], 'url': ''}}
            elif str(value.get('mime_type') or '').startswith('image/'):
                image_key = 'data'
            if image_key and isinstance(value.get(image_key), str) and value[image_key].startswith('data:image/'):
                count += 1
                return {**value, image_key: ''}
            return {key: visit(item) for key, item in value.items()}
        if isinstance(value, list):
            return [visit(item) for item in value]
        return value
    return visit(payload), count


def validate_request_budget(payload: Mapping[str, Any], *, model: str, output_tokens: int | None) -> dict[str, int | None]:
    try:
        maximum = int(os.environ.get('AI_REQUEST_MAX_BYTES', '1048576'))
        image_maximum = int(os.environ.get('AI_IMAGE_REQUEST_MAX_BYTES', '83886080'))
        windows = json.loads(os.environ.get('AI_MODEL_CONTEXT_WINDOWS', '{}'))
        image_bounds = json.loads(os.environ.get('AI_MODEL_IMAGE_TOKEN_UPPER_BOUNDS', '{}'))
        if min(maximum, image_maximum) < 1 or not isinstance(windows, dict) or not isinstance(image_bounds, dict):
            raise ValueError()
        window = windows.get(model)
        if window is not None and (isinstance(window, bool) or not isinstance(window, int) or window < 1):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError('AI_REQUEST_BUDGET_CONFIG_INVALID') from None
    size = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
    text_payload, image_count = _text_request(payload)
    text_size = len(json.dumps(text_payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
    total_maximum = image_maximum if image_count else maximum
    if size > total_maximum or text_size > maximum:
        raise ValueError(f'AI_REQUEST_BYTE_BUDGET_EXCEEDED: {size}/{text_size} > {total_maximum}/{maximum}')
    token_bound = text_size
    if image_count:
        per_image = image_bounds.get(model)
        if per_image is not None and (isinstance(per_image, bool) or not isinstance(per_image, int) or per_image < 1):
            raise ValueError('AI_REQUEST_BUDGET_CONFIG_INVALID')
        token_bound = text_size + image_count * per_image if per_image else None
    # UTF-8 byte count is a conservative upper bound for textual tokenizers.
    # This is admission control, never a claim about billing token usage.
    if window is not None:
        if payload.get('previous_response_id') or payload.get('is_new_session') is False:
            raise ValueError('AI_REQUEST_CONTEXT_HISTORY_UNBOUNDED')
        if output_tokens is None:
            raise ValueError('AI_REQUEST_OUTPUT_BUDGET_REQUIRED')
        if token_bound is None:
            raise ValueError('AI_IMAGE_CONTEXT_BUDGET_REQUIRED')
        if token_bound + output_tokens > window:
            raise ValueError(f'AI_REQUEST_CONTEXT_BUDGET_EXCEEDED: {token_bound} + {output_tokens} > {window}')
    return {'serializedBytes': size, 'inputTokenUpperBound': token_bound, 'reservedOutputTokens': output_tokens or 0}
