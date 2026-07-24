from __future__ import annotations

import base64

from ati_shared_sdk.llm.service import (
    LlmProviderConfig,
    _build_chat_request_payload,
    _resolve_upstream_chat_url,
    _resolve_upstream_health_url,
)


def test_openai_compatible_base_url_resolves_standard_endpoints() -> None:
    assert (
        _resolve_upstream_chat_url(
            "https://provider.example/v1",
            provider="openai_compatible",
        )
        == "https://provider.example/v1/chat/completions"
    )
    assert (
        _resolve_upstream_health_url(
            "https://provider.example/v1",
            provider="openai_compatible",
        )
        == "https://provider.example/v1/models"
    )


def test_openai_compatible_full_chat_url_is_not_duplicated() -> None:
    assert (
        _resolve_upstream_chat_url(
            "https://provider.example/v1/chat/completions",
            provider="openai-compatible",
        )
        == "https://provider.example/v1/chat/completions"
    )


def test_openai_compatible_request_inlines_text_attachments() -> None:
    report = '{"schemaVersion":"spec-runtime-report-v1","netPnl":12.5}'
    encoded = base64.b64encode(report.encode()).decode()
    payload = _build_chat_request_payload(
        config=LlmProviderConfig(
            provider="openai_compatible",
            url="https://provider.example/v1",
            model="test-model",
        ),
        prompt="Evaluate current_report.json.",
        attachments=[
            {
                "name": "current_report.json",
                "mime_type": "application/json",
                "data": f"data:application/json;base64,{encoded}",
            }
        ],
    )

    message = payload["messages"][0]
    assert payload == {
        "messages": [message],
        "model": "test-model",
        "stream": True,
    }
    assert "attachments" not in message
    assert "current_report.json" in message["content"]
    assert report in message["content"]


def test_local_http_request_preserves_attachment_extension() -> None:
    attachment = {
        "name": "current_report.json",
        "mime_type": "application/json",
        "data": "data:application/json;base64,e30=",
    }
    payload = _build_chat_request_payload(
        config=LlmProviderConfig(provider="local_http", url="http://provider/chat"),
        prompt="Evaluate.",
        attachments=[attachment],
    )

    assert payload["messages"][0]["attachments"] == [attachment]
    assert payload["is_new_session"] is True
