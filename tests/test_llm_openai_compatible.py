from __future__ import annotations

import base64
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import (
    LlmFailoverPolicy,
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
    provider_5xx = [item for item in notifications if item["event"] == "cloud.llm.provider_5xx"]
    assert len(provider_5xx) == 1
    assert provider_5xx[0]["statusCode"] == 502
    assert provider_5xx[0]["providerId"] == "provider-1"
    assert provider_5xx[0]["module"] == "test_module"
    assert any(item["event"] == "cloud.llm.all_providers_unavailable" for item in notifications)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "error_payload"),
    [
        (429, {"error": {"code": "insufficient_quota", "message": "quota exhausted"}}),
        (402, {"detail": "insufficient_credits"}),
    ],
    ids=["429-insufficient-quota", "402-insufficient-credits"],
)
async def test_llm_service_immediately_fails_over_when_quota_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    error_payload: dict[str, object],
) -> None:
    primary = LlmProviderConfig(
        provider_id="primary",
        name="Primary",
        url="https://primary.example/v1",
        model="primary-model",
        priority=0,
    )
    backup = LlmProviderConfig(
        provider_id="backup",
        name="Backup",
        url="https://backup.example/v1",
        model="backup-model",
        priority=10,
    )
    calls: list[str] = []
    notifications: list[dict[str, object]] = []

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        config = kwargs["config"]
        calls.append(config.provider_id)  # type: ignore[union-attr]
        if config.provider_id == "primary":  # type: ignore[union-attr]
            response = httpx.Response(
                status_code,
                request=httpx.Request("POST", "https://primary.example/v1/chat/completions"),
                json=error_payload,
            )
            raise httpx.HTTPStatusError(
                "quota exhausted",
                request=response.request,
                response=response,
            )
        return '{"ok":true}', {"total_tokens": 4}

    async def notify(details: object) -> None:
        notifications.append(dict(details))  # type: ignore[arg-type]

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: primary,
            get_active_provider_id=lambda: "primary",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
            list_providers=lambda: [primary, backup],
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

    result = await service.run(module="test_module", variables={}, request_id="request-1")

    assert result.ok is True
    assert result.model == "backup-model"
    assert calls == ["primary", "backup"]
    assert [item["event"] for item in notifications] == [
        "cloud.llm.provider_quota_exhausted",
        "cloud.llm.provider_failover",
    ]
    runtime = service.runtime_status()
    primary_state = next(item for item in runtime["providers"] if item["providerId"] == "primary")
    assert primary_state["status"] == "quota_exhausted"
    assert primary_state["failureReason"] == "quota_exhausted"
    assert runtime["effectiveProviderId"] == "backup"


@pytest.mark.asyncio
async def test_llm_service_retries_transient_5xx_once_before_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = LlmProviderConfig(provider_id="primary", url="https://primary.example/v1", priority=0)
    backup = LlmProviderConfig(provider_id="backup", url="https://backup.example/v1", priority=10)
    calls: list[str] = []

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        config = kwargs["config"]
        calls.append(config.provider_id)  # type: ignore[union-attr]
        if config.provider_id == "primary":  # type: ignore[union-attr]
            response = httpx.Response(
                503,
                request=httpx.Request("POST", "https://primary.example/v1/chat/completions"),
            )
            raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)
        return '{"ok":true}', None

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", _async_sleep_noop)
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: primary,
            get_active_provider_id=lambda: "primary",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
            list_providers=lambda: [primary, backup],
        ),
        template_store=SimpleNamespace(
            refresh=_async_noop,
            find_template=lambda *_args: LlmPromptTemplate(
                id="template-1",
                module="test_module",
                name="Test",
                template="Hello",
            ),
        ),
        log_store=SimpleNamespace(log_request=lambda **_kwargs: "log-1"),
    )

    result = await service.run(module="test_module", variables={})

    assert result.ok is True
    assert calls == ["primary", "primary", "backup"]


async def _async_noop() -> None:
    return None


async def _async_sleep_noop(_seconds: float) -> None:
    return None
