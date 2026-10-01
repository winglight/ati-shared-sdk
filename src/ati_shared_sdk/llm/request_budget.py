"""Pre-dispatch limits for the complete serialized provider request."""
import json
import os
from typing import Any, Mapping


def validate_request_budget(payload: Mapping[str, Any], *, model: str, output_tokens: int | None) -> dict[str, int]:
    try:
        maximum = int(os.environ.get('AI_REQUEST_MAX_BYTES', '1048576'))
        windows = json.loads(os.environ.get('AI_MODEL_CONTEXT_WINDOWS', '{}'))
        if maximum < 1 or not isinstance(windows, dict):
            raise ValueError()
        window = windows.get(model)
        if window is not None and (isinstance(window, bool) or not isinstance(window, int) or window < 1):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError('AI_REQUEST_BUDGET_CONFIG_INVALID') from None
    size = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
    if size > maximum:
        raise ValueError(f'AI_REQUEST_BYTE_BUDGET_EXCEEDED: {size} > {maximum}')
    # UTF-8 byte count is a conservative upper bound for textual tokenizers.
    # This is admission control, never a claim about billing token usage.
    if window is not None:
        if payload.get('previous_response_id') or payload.get('is_new_session') is False:
            raise ValueError('AI_REQUEST_CONTEXT_HISTORY_UNBOUNDED')
        if output_tokens is None:
            raise ValueError('AI_REQUEST_OUTPUT_BUDGET_REQUIRED')
        if size + output_tokens > window:
            raise ValueError(f'AI_REQUEST_CONTEXT_BUDGET_EXCEEDED: {size} + {output_tokens} > {window}')
    return {'serializedBytes': size, 'inputTokenUpperBound': size, 'reservedOutputTokens': output_tokens or 0}
