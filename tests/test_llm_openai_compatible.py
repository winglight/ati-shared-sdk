from __future__ import annotations

import base64
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import (
    LlmPromptTemplate,
    LlmProviderConfig,
    LlmService,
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


@pytest.mark.asyncio
async def test_health_falls_back_to_configured_endpoint_and_accepts_any_http_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested_urls: list[str] = []

    class Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, url: str, **_kwargs: object) -> httpx.Response:
            requested_urls.append(url)
            request = httpx.Request("GET", url)
            if url.endswith("/healthz"):
                return httpx.Response(404, request=request)
            return httpx.Response(
                200,
                request=request,
                json={"status": "unhealthy", "note": "endpoint is reachable"},
            )

    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", Client)
    config = LlmProviderConfig(
        provider="local_http",
        url="https://provider.example/api",
    )
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: config,
        ),
        template_store=SimpleNamespace(),
        log_store=SimpleNamespace(),
    )

    result = await service.check_health()

    assert requested_urls == [
        "https://provider.example/api/healthz",
        "https://provider.example/api",
    ]
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["url"] == "https://provider.example/api"


@pytest.mark.asyncio
async def test_llm_service_notifies_once_for_upstream_5xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notifications: list[dict[str, object]] = []
    config = LlmProviderConfig(
        provider_id="provider-1",
        provider="openai_compatible",
        name="Provider One",
        url="https://provider.example/v1",
        model="test-model",
    )

    async def fail_request(**_kwargs: object) -> tuple[str, dict[str, int] | None]:
        response = httpx.Response(
            502,
            request=httpx.Request(
                "POST",
                "https://provider.example/v1/chat/completions",
            ),
        )
        raise httpx.HTTPStatusError(
            "bad gateway",
            request=response.request,
            response=response,
        )

    async def notify(details: object) -> None:
        notifications.append(dict(details))  # type: ignore[arg-type]

    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_chat_completion",
        fail_request,
    )
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: config,
        ),
        template_store=SimpleNamespace(
            refresh=_async_noop,
            find_template=lambda *_args: LlmPromptTemplate(
                id="template-1",
                module="test_module",
                group="test",
                name="Test",
                template="Hello",
            ),
        ),
        log_store=SimpleNamespace(log_request=lambda **_kwargs: "log-1"),
        upstream_5xx_notifier=notify,
    )

    result = await service.run(module="test_module", variables={})

    assert result.ok is False
    assert len(notifications) == 1
    assert notifications[0]["statusCode"] == 502
    assert notifications[0]["providerId"] == "provider-1"
    assert notifications[0]["module"] == "test_module"


async def _async_noop() -> None:
    return None
