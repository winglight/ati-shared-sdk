from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.service import (
    LlmFailoverPolicy,
    LlmPromptTemplate,
    LlmProviderConfig,
    LlmProviderRateLimitError,
    LlmService,
    _build_chat_request_payload,
    _request_chat_completion,
    _request_openai_response_once,
    _resolve_upstream_chat_url,
    _resolve_upstream_health_url,
    extract_json_payload,
)
from ati_shared_sdk.llm.governor import LlmRequestPermit, llm_request_context


def test_extract_json_payload_accepts_provider_citation_newlines_after_valid_structure() -> None:
    payload = extract_json_payload(
        '{"workflow":{"workflowId":"wf-test"},"summary":"Generated workflow.\n\nsource_label\n\n"}'
        ']()]()_]()'
    )

    assert payload == {
        "workflow": {"workflowId": "wf-test"},
        "summary": "Generated workflow.\n\nsource_label\n\n",
    }


def test_extract_json_payload_accepts_provider_reasoning_prefix_and_citation_suffix() -> None:
    payload = extract_json_payload(
        '思考了 2m 40s\n\n'
        '{"patch":{"nodes":[]},"summary":"Generated revision.\n\nsource_label\n\n"}'
        '\n\n来源'
    )

    assert payload == {
        "patch": {"nodes": []},
        "summary": "Generated revision.\n\nsource_label\n\n",
    }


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


def test_deepseek_and_openrouter_use_openai_compatible_endpoints() -> None:
    assert (
        _resolve_upstream_chat_url(
            "https://api.deepseek.com/v1",
            provider="deepseek",
        )
        == "https://api.deepseek.com/v1/chat/completions"
    )
    assert (
        _resolve_upstream_health_url(
            "https://api.deepseek.com/v1",
            provider="deepseek",
        )
        == "https://api.deepseek.com/v1/models"
    )
    assert (
        _resolve_upstream_chat_url(
            "https://openrouter.ai/api/v1",
            provider="openrouter",
        )
        == "https://openrouter.ai/api/v1/chat/completions"
    )
    assert (
        _resolve_upstream_health_url(
            "https://openrouter.ai/api/v1",
            provider="openrouter",
        )
        == "https://openrouter.ai/api/v1/models"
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


def test_local_http_request_can_continue_current_web_session() -> None:
    payload = _build_chat_request_payload(
        config=LlmProviderConfig(provider="local_http", url="http://provider/chat"),
        prompt="Continue.",
        attachments=[],
        is_new_session=False,
    )

    assert payload["is_new_session"] is False


@pytest.mark.asyncio
async def test_local_http_request_stops_at_terminal_event_when_connection_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Response:
        status_code = 200

        async def __aenter__(self) -> "Response":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            yield b'{"content":"{\\"ok\\":true}"}\n'
            # The Web AI bridge can leave both the HTTP connection and the
            # terminal NDJSON line open, without a trailing newline.
            yield b'{"provider":"chatgpt","done":true}'
            await asyncio.Event().wait()

    class Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def stream(self, *_args: object, **_kwargs: object) -> Response:
            return Response()

    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", Client)

    result = await asyncio.wait_for(
        _request_chat_completion(
            config=LlmProviderConfig(provider="local_http", url="http://provider/chat"),
            prompt="Generate.",
        ),
        timeout=0.5,
    )

    assert result == '{"ok":true}'


@pytest.mark.asyncio
async def test_openai_responses_request_uses_previous_response_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Client:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> httpx.Response:
            captured.update(url=url, payload=kwargs["json"])
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={
                    "id": "resp-next",
                    "output_text": "{\"ok\":true}",
                    "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
                },
            )

    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", Client)
    text, usage, response_id = await _request_openai_response_once(
        config=LlmProviderConfig(
            provider="openai_compatible",
            url="https://provider.example/v1",
            model="test-model",
            stream=False,
        ),
        prompt="Continue.",
        previous_response_id="resp-previous",
    )

    assert captured["url"] == "https://provider.example/v1/responses"
    assert captured["payload"]["previous_response_id"] == "resp-previous"  # type: ignore[index]
    assert text == "{\"ok\":true}"
    assert response_id == "resp-next"
    assert usage == {"promptTokens": 12, "completionTokens": 3, "totalTokens": 15}


@pytest.mark.asyncio
async def test_expired_openai_continuation_retries_as_new_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_ids: list[str | None] = []

    async def response_request(**kwargs: object):
        previous_id = kwargs["previous_response_id"]
        previous_ids.append(previous_id)  # type: ignore[arg-type]
        if previous_id:
            response = httpx.Response(
                400,
                request=httpx.Request("POST", "https://provider.example/v1/responses"),
            )
            raise httpx.HTTPStatusError(
                "invalid previous response",
                request=response.request,
                response=response,
            )
        return '{"ok":true}', None, "resp-new"

    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_openai_response_once",
        response_request,
    )
    completion = await _request_chat_completion(
        config=LlmProviderConfig(
            provider="openai_compatible",
            url="https://provider.example/v1",
            model="test-model",
        ),
        prompt="Complete authoritative input.",
        continuation={"responseId": "resp-expired"},
        reuse_session=True,
    )

    assert str(completion) == '{"ok":true}'
    assert completion.response_id == "resp-new"
    assert previous_ids == ["resp-expired", None]


@pytest.mark.asyncio
async def test_compatible_provider_without_responses_uses_stateless_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def response_request(**_kwargs: object):
        response = httpx.Response(
            404,
            request=httpx.Request("POST", "https://provider.example/v1/responses"),
        )
        raise httpx.HTTPStatusError(
            "not found",
            request=response.request,
            response=response,
        )

    async def chat_request(**_kwargs: object):
        return '{"ok":true}', {"promptTokens": 4, "completionTokens": 2, "totalTokens": 6}

    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_openai_response_once",
        response_request,
    )
    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_chat_completion_once",
        chat_request,
    )
    completion = await _request_chat_completion(
        config=LlmProviderConfig(
            provider="openai_compatible",
            url="https://provider.example/v1",
            model="test-model",
        ),
        prompt="Complete authoritative input.",
    )

    assert str(completion) == '{"ok":true}'
    assert completion.response_id is None
    assert completion.token_usage == {
        "promptTokens": 4,
        "completionTokens": 2,
        "totalTokens": 6,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("status,ready", [("unhealthy", False), ("ok", True), ("", True)])
async def test_health_falls_back_to_configured_endpoint_and_respects_explicit_readiness(
    monkeypatch: pytest.MonkeyPatch, status: str, ready: bool,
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
                json={"status": status, "note": "endpoint is reachable"},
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
    assert result["ok"] is ready
    assert result["status_code"] == 200
    assert result["url"] == "https://provider.example/api"


@pytest.mark.asyncio
async def test_provider_test_prompt_sends_real_minimal_generation_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict[str, object]] = []
    config = LlmProviderConfig(
        provider_id="provider-1",
        provider="openai_compatible",
        url="https://provider.example/v1",
        model="test-model",
        timeout_seconds=30,
    )

    async def request_completion(**kwargs: object) -> str:
        requests.append(kwargs)
        return "Hello!"

    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_chat_completion",
        request_completion,
    )
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: config,
        ),
        template_store=SimpleNamespace(),
        log_store=SimpleNamespace(),
    )

    result = await service.test_prompt(prompt="hi")

    assert requests == [{"config": config, "prompt": "hi", "max_attempts": 1, "dispatch_guard": None}]
    assert result["ok"] is True
    assert result["response"] == "Hello!"
    assert result["model"] == "test-model"
    assert result["url"] == "https://provider.example/v1/chat/completions"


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
async def test_llm_service_switches_immediately_on_first_transient_5xx(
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
    assert calls == ["primary", "backup"]


@pytest.mark.asyncio
async def test_llm_service_max_attempts_one_skips_same_provider_retry_but_keeps_failover(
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

    result = await service.run(module="test_module", variables={}, max_attempts=1)

    assert result.ok is True
    assert calls == ["primary", "backup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_limit", [0, 1, 99, None])
@pytest.mark.parametrize("failover_enabled", [True, False])
async def test_legacy_caller_provider_limit_cannot_control_central_failover(
    monkeypatch: pytest.MonkeyPatch, caplog, legacy_limit, failover_enabled,
) -> None:
    primary = LlmProviderConfig(provider_id="primary", url="https://primary.example/v1", priority=0)
    backup = LlmProviderConfig(provider_id="backup", url="https://backup.example/v1", priority=10)
    calls: list[str] = []

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        config = kwargs["config"]
        calls.append(config.provider_id)  # type: ignore[union-attr]
        response = httpx.Response(
            503,
            request=httpx.Request("POST", "https://primary.example/v1/chat/completions"),
        )
        raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: primary,
            get_active_provider_id=lambda: "primary",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=failover_enabled),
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

    result = await service.run(
        module="test_module",
        variables={},
        max_attempts=1,
        max_providers=legacy_limit,
    )

    assert result.ok is False
    assert calls == (["primary", "backup"] if failover_enabled else ["primary"])
    assert "max_providers task option ignored" in caplog.text


@pytest.mark.asyncio
async def test_llm_service_max_attempts_one_respects_disabled_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = LlmProviderConfig(provider_id="primary", url="https://primary.example/v1", priority=0)
    backup = LlmProviderConfig(provider_id="backup", url="https://backup.example/v1", priority=10)
    calls: list[str] = []

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        config = kwargs["config"]
        calls.append(config.provider_id)  # type: ignore[union-attr]
        response = httpx.Response(
            503,
            request=httpx.Request("POST", "https://primary.example/v1/chat/completions"),
        )
        raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: primary,
            get_active_provider_id=lambda: "primary",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=False),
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

    result = await service.run(module="test_module", variables={}, max_attempts=1)

    assert result.ok is False
    assert calls == ["primary"]


@pytest.mark.asyncio
async def test_llm_service_reports_when_no_provider_is_enabled() -> None:
    disabled = LlmProviderConfig(
        provider_id="web-ai",
        name="Web AI",
        enabled=False,
        url="http://provider.example/chat",
    )
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: disabled,
            get_active_provider_id=lambda: "web-ai",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=False),
            list_providers=lambda: [disabled],
        ),
        template_store=SimpleNamespace(refresh=_async_noop),
        log_store=SimpleNamespace(log_request=lambda **_kwargs: "log-1"),
    )

    result = await service.run(module="test_module", variables={})

    assert result.ok is False
    assert "No AI provider is enabled" in str(result.error)
    assert "Cloud Platform > LLM Providers" in str(result.error)
    assert "error_code=LLM_NO_ENABLED_PROVIDER" in str(result.error)


@pytest.mark.asyncio
async def test_llm_service_replaces_connect_error_with_actionable_provider_diagnosis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = LlmProviderConfig(
        provider_id="web-ai",
        name="Web AI",
        url="http://provider.example/chat",
    )

    async def request(**_kwargs: object) -> tuple[str, None]:
        raise httpx.ConnectError("All connection attempts failed")

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: provider,
            get_active_provider_id=lambda: "web-ai",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=False),
            list_providers=lambda: [provider],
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

    result = await service.run(module="test_module", variables={}, max_attempts=1)

    assert result.ok is False
    assert "Cannot connect to AI provider 'Web AI'" in str(result.error)
    assert "endpoint is not running or is unreachable" in str(result.error)
    assert "provider=web-ai" in str(result.error)
    assert "error_code=AI_PROVIDER_CONNECTION_FAILED" in str(result.error)
    assert "All connection attempts failed" not in str(result.error)


@pytest.mark.asyncio
async def test_llm_service_timeout_caps_complete_failover_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = LlmProviderConfig(
        provider_id="primary", url="https://primary.example/v1", priority=0
    )
    hanging_backup = LlmProviderConfig(
        provider_id="hanging-backup", url="https://backup.example/v1", priority=10
    )
    never_reached = LlmProviderConfig(
        provider_id="never-reached", url="https://last.example/v1", priority=20
    )
    calls: list[str] = []

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        config = kwargs["config"]
        calls.append(config.provider_id)  # type: ignore[union-attr]
        if config.provider_id == "primary":  # type: ignore[union-attr]
            response = httpx.Response(
                503,
                request=httpx.Request(
                    "POST", "https://primary.example/v1/chat/completions"
                ),
            )
            raise httpx.HTTPStatusError(
                "unavailable", request=response.request, response=response
            )
        await asyncio.Event().wait()
        return '{"ok":true}', None

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=lambda: primary,
            get_active_provider_id=lambda: "primary",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
            list_providers=lambda: [primary, hanging_backup, never_reached],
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

    started_at = time.perf_counter()
    result = await service.run(
        module="test_module",
        variables={},
        max_attempts=1,
        timeout_seconds=1,
    )

    assert result.ok is False
    assert "error_code=LLM_RUN_TIMEOUT" in str(result.error)
    assert calls == ["primary", "hanging-backup"]
    assert time.perf_counter() - started_at < 2
    assert result.request_payload["providerAttempts"][-1]["reason"] == "run_timeout"


@pytest.mark.asyncio
async def test_web_ai_reuses_only_the_current_users_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []
    config = LlmProviderConfig(
        provider_id="web-ai",
        provider="local_http",
        url="http://web-ai.example/chat",
    )

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        calls.append(bool(kwargs["reuse_session"]))
        return '{"ok":true}', None

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = _test_llm_service(config)

    first_a = await service.run(
        module="test_module",
        variables={},
        continuation_key="tenant:user-a:session-a",
    )
    second_a = await service.run(
        module="test_module",
        variables={},
        continuation=first_a.continuation,
        continuation_key="tenant:user-a:session-a",
    )
    first_b = await service.run(
        module="test_module",
        variables={},
        continuation_key="tenant:user-b:session-b",
    )
    resumed_a_after_b = await service.run(
        module="test_module",
        variables={},
        continuation=second_a.continuation,
        continuation_key="tenant:user-a:session-a",
    )

    assert first_a.ok and second_a.ok and first_b.ok and resumed_a_after_b.ok
    assert calls == [False, True, False, False]


@pytest.mark.asyncio
async def test_web_ai_attachment_retry_starts_clean_instead_of_uploading_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[bool, int]] = []
    config = LlmProviderConfig(
        provider_id="web-ai",
        provider="local_http",
        url="http://web-ai.example/chat",
    )

    async def request(**kwargs: object) -> tuple[str, dict[str, int] | None]:
        attachments = kwargs.get("attachments")
        attachment_count = len(attachments) if isinstance(attachments, list) else 0
        calls.append((bool(kwargs["reuse_session"]), attachment_count))
        if len(calls) == 2:
            raise LlmProviderRateLimitError("request too frequent after upload", provider="chatgpt", retry_after=1)
        return '{"ok":true}', None

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", _async_sleep_noop)
    service = _test_llm_service(config)
    variables = {
        "files": [
            {
                "name": "strategy_intent.json",
                "content": '{"summary":"manual"}',
                "mime_type": "application/json",
            }
        ]
    }

    first = await service.run(
        module="test_module",
        variables=variables,
        continuation_key="tenant:user:session",
    )
    second = await service.run(
        module="test_module",
        variables=variables,
        continuation=first.continuation,
        continuation_key="tenant:user:session",
    )

    assert first.ok and second.ok
    assert calls == [(False, 1), (True, 1), (False, 1)]


@pytest.mark.asyncio
async def test_web_ai_opens_circuit_after_first_transient_request_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = LlmProviderConfig(
        provider_id="web-ai",
        provider="local_http",
        url="http://web-ai.example/chat",
    )
    calls = 0

    async def request(**_kwargs: object) -> tuple[str, dict[str, int] | None]:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise httpx.ReadTimeout("temporary Web AI timeout")
        return '{"ok":true}', None

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", _async_sleep_noop)
    service = _test_llm_service(config)

    first = await service.run(module="test_module", variables={})
    status_after_failure = service.runtime_status()["providers"][0]
    second = await service.run(module="test_module", variables={})

    assert first.ok is False
    assert status_after_failure["status"] == "open"
    assert status_after_failure["consecutiveFailures"] == 1
    assert second.ok is False
    assert calls == 1
    assert service.runtime_status()["providers"][0]["consecutiveFailures"] == 1


@pytest.mark.asyncio
async def test_web_ai_circuit_prevents_repeated_dispatch_after_first_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = LlmProviderConfig(
        provider_id="web-ai",
        provider="local_http",
        url="http://web-ai.example/chat",
    )
    calls = 0

    async def request(**_kwargs: object) -> tuple[str, dict[str, int] | None]:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("temporary Web AI timeout")

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", _async_sleep_noop)
    service = _test_llm_service(config)

    results = [
        await service.run(module="test_module", variables={})
        for _ in range(3)
    ]
    status_after_failures = service.runtime_status()["providers"][0]
    skipped = await service.run(module="test_module", variables={})

    assert all(result.ok is False for result in results)
    assert status_after_failures["status"] == "open"
    assert status_after_failures["consecutiveFailures"] == 1
    assert skipped.ok is False
    assert "LLM_ALL_PROVIDERS_UNAVAILABLE" in str(skipped.error)
    assert calls == 1


@pytest.mark.asyncio
async def test_openai_continuation_requires_same_provider_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []
    current = {
        "config": LlmProviderConfig(
            provider_id="openai-main",
            provider="openai_compatible",
            url="https://api.openai.example/v1",
            model="model-a",
        )
    }

    class Completion(str):
        token_usage = None
        response_id = "resp-next"

    async def request(**kwargs: object) -> Completion:
        calls.append(bool(kwargs["reuse_session"]))
        return Completion('{"ok":true}')

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = _test_llm_service(current["config"], config_getter=lambda: current["config"])

    first = await service.run(module="test_module", variables={})
    second = await service.run(
        module="test_module",
        variables={},
        continuation=first.continuation,
    )
    current["config"] = LlmProviderConfig(
        provider_id="openai-main",
        provider="openai_compatible",
        url="https://api.openai.example/v1",
        model="model-b",
    )
    after_model_switch = await service.run(
        module="test_module",
        variables={},
        continuation=second.continuation,
    )

    assert first.ok and second.ok and after_model_switch.ok
    assert calls == [False, True, False]


def _test_llm_service(
    config: LlmProviderConfig,
    *,
    config_getter=None,
) -> LlmService:
    return LlmService(
        config_store=SimpleNamespace(
            refresh=_async_noop,
            get_config=config_getter or (lambda: config),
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


@pytest.mark.asyncio
async def test_render_request_prompt_identifies_the_exact_live_template() -> None:
    service = _test_llm_service(
        LlmProviderConfig(
            provider_id="openai-main",
            provider="openai_compatible",
            url="https://api.openai.example/v1",
            model="model-a",
        )
    )

    rendered = await service.render_request_prompt(module="test_module", variables={})

    assert rendered["templateId"] == "template-1"
    assert rendered["templateUpdatedAt"] is None
    assert rendered["templateContentHash"] == hashlib.sha256(b"Hello").hexdigest()
    assert rendered["prompt"].endswith("Hello")


@pytest.mark.asyncio
async def test_llm_service_uses_governor_and_propagates_background_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, object]] = []

    class Governor:
        def policy_payload(self) -> dict[str, object]:
            return {"minimumRestSeconds": 60}

        async def acquire(self, **kwargs: object) -> LlmRequestPermit:
            events.append(("acquire", kwargs["priority"]))
            return LlmRequestPermit(
                provider_id=str(kwargs["provider_id"]),
                token="permit-1",
                scope_key="scope",
                acquired_at_ms=1,
            )

        async def release(self, permit: LlmRequestPermit, **kwargs: object) -> None:
            events.append(("release", kwargs["outcome"]))

    async def request(**_kwargs: object) -> str:
        return '{"ok":true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = _test_llm_service(
        LlmProviderConfig(
            provider_id="web-ai",
            provider="local_http",
            url="http://web-ai.example/chat",
        )
    )
    service.set_request_governor(Governor())  # type: ignore[arg-type]

    with llm_request_context(priority="background"):
        result = await service.run(module="test_module", variables={})

    assert result.ok is True
    assert events == [("acquire", "background"), ("release", "success")]
    assert service.runtime_status()["requestGovernorPolicy"] == {
        "minimumRestSeconds": 60
    }


@pytest.mark.asyncio
async def test_llm_service_releases_governor_permit_when_request_is_canceled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_started = asyncio.Event()
    releases: list[str] = []

    class Governor:
        def policy_payload(self) -> dict[str, object]:
            return {"maximumInFlight": 1}

        async def acquire(self, **_kwargs: object) -> LlmRequestPermit:
            return LlmRequestPermit(
                provider_id="web-ai",
                token="permit-1",
                scope_key="scope",
                acquired_at_ms=1,
            )

        async def release(self, _permit: LlmRequestPermit, **kwargs: object) -> None:
            releases.append(str(kwargs["outcome"]))

    async def wait_forever(**_kwargs: object) -> str:
        request_started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_chat_completion", wait_forever
    )
    service = _test_llm_service(
        LlmProviderConfig(
            provider_id="web-ai",
            provider="local_http",
            url="http://web-ai.example/chat",
        )
    )
    service.set_request_governor(Governor())  # type: ignore[arg-type]

    task = asyncio.create_task(service.run(module="test_module", variables={}))
    await request_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert releases == ["canceled"]


@pytest.mark.asyncio
async def test_interactive_web_ai_request_overtakes_waiting_background_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    background_waiting = asyncio.Event()
    interactive_finished = asyncio.Event()
    request_order: list[str] = []

    class Governor:
        def policy_payload(self) -> dict[str, object]:
            return {"maximumInFlight": 1}

        async def acquire(self, **kwargs: object) -> LlmRequestPermit:
            priority = str(kwargs["priority"])
            if priority == "background":
                background_waiting.set()
                await interactive_finished.wait()
            return LlmRequestPermit(
                provider_id="web-ai",
                token=priority,
                scope_key="scope",
                acquired_at_ms=1,
                metadata={"priority": priority},
            )

        async def release(self, permit: LlmRequestPermit, **_kwargs: object) -> None:
            if permit.metadata["priority"] == "interactive":
                interactive_finished.set()

    async def request(**_kwargs: object) -> str:
        request_order.append("background" if background_waiting.is_set() and interactive_finished.is_set() else "interactive")
        return '{"ok":true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = _test_llm_service(
        LlmProviderConfig(
            provider_id="web-ai",
            provider="local_http",
            url="http://web-ai.example/chat",
        )
    )
    service.set_request_governor(Governor())  # type: ignore[arg-type]

    async def run_background():
        with llm_request_context(priority="background"):
            return await service.run(module="test_module", variables={})

    async def run_interactive():
        with llm_request_context(priority="interactive"):
            return await service.run(module="test_module", variables={})

    background_task = asyncio.create_task(run_background())
    await background_waiting.wait()
    interactive_result = await run_interactive()
    background_result = await background_task

    assert interactive_result.ok and background_result.ok
    assert request_order == ["interactive", "background"]


@pytest.mark.asyncio
async def test_llm_service_reports_retry_after_to_governor_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    releases: list[tuple[str, int | None]] = []

    class Governor:
        def policy_payload(self) -> dict[str, object]:
            return {"rateLimitFloorSeconds": 900}

        async def acquire(self, **_kwargs: object) -> LlmRequestPermit:
            return LlmRequestPermit(
                provider_id="web-ai",
                token="permit-1",
                scope_key="scope",
                acquired_at_ms=1,
            )

        async def release(self, _permit: LlmRequestPermit, **kwargs: object) -> None:
            releases.append(
                (str(kwargs["outcome"]), kwargs["retry_after_seconds"])  # type: ignore[arg-type]
            )

    async def rate_limited(**_kwargs: object) -> str:
        if releases:
            return '{"ok":true}'
        raise LlmProviderRateLimitError(
            "request too frequent",
            provider="chatgpt",
            retry_after=900,
        )

    monkeypatch.setattr(
        "ati_shared_sdk.llm.service._request_chat_completion", rate_limited
    )
    service = _test_llm_service(
        LlmProviderConfig(
            provider_id="web-ai",
            provider="local_http",
            url="http://web-ai.example/chat",
        )
    )
    service.set_request_governor(Governor())  # type: ignore[arg-type]

    waits = []
    async def wait(seconds):
        waits.append(seconds)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", wait)
    result = await service.run(module="test_module", variables={}, max_attempts=1)

    assert result.ok is True
    assert waits == pytest.approx([900], abs=0.1)
    assert releases == [("rate_limited", 900), ("success", None)]


async def _async_noop() -> None:
    return None


async def _async_sleep_noop(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_provider_policy_controls_are_not_public_task_parameters():
    import inspect
    assert "max_providers" not in inspect.signature(LlmService.run).parameters
    assert "max_providers" not in inspect.signature(LlmService._run_once).parameters
    service = LlmService(config_store=SimpleNamespace(), template_store=SimpleNamespace(), log_store=SimpleNamespace())
    with pytest.raises(TypeError, match="Unsupported LLM task option"):
        await service.run(module="test", variables={}, provider_id="override")


@pytest.mark.asyncio
async def test_provider_switch_does_not_reset_task_execution_deadline(monkeypatch):
    primary = LlmProviderConfig(provider_id="primary", url="https://primary.example/v1")
    backup = LlmProviderConfig(provider_id="backup", url="https://backup.example/v1")
    calls = []
    async def request(**kwargs):
        provider = kwargs["config"].provider_id
        calls.append(provider)
        await asyncio.sleep(0.65)
        if provider == "primary":
            raise httpx.ConnectError("offline fixture")
        return '{"ok":true}', None
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(config_store=SimpleNamespace(refresh=_async_noop,
        get_config=lambda: primary, get_active_provider_id=lambda: "primary",
        get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
        list_providers=lambda: [primary, backup]),
        template_store=SimpleNamespace(refresh=_async_noop,
            find_template=lambda *_: LlmPromptTemplate(id="fixture", module="test", name="Test", template="Hello")),
        log_store=SimpleNamespace(log_request=lambda **_: "log"))
    result = await service.run(module="test", variables={}, max_attempts=1, timeout_seconds=1)
    assert result.ok is False
    assert "LLM_RUN_TIMEOUT" in result.error
    assert calls == ["primary", "backup"]


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['connect', '5xx'])
async def test_first_transport_failure_disables_alerts_and_continues_same_request(monkeypatch, kind):
    primary = LlmProviderConfig(provider_id='primary', url='https://primary.example')
    backup = LlmProviderConfig(provider_id='backup', url='https://backup.example')
    service = _test_llm_service(primary)
    service._config_store.list_providers = lambda: [primary, backup]
    service._config_store.get_failover_policy = lambda: LlmFailoverPolicy(enabled=True)
    disabled, events, calls = [], [], []
    async def disable(config):
        disabled.append(config.provider_id)
        return True
    async def notify(payload):
        events.append(payload)
    service._config_store.disable_failed_provider = disable
    service._upstream_5xx_notifier = notify
    async def request(**kwargs):
        calls.append((kwargs['config'].provider_id, kwargs['prompt']))
        if kwargs['config'] == primary:
            if kind == 'connect':
                raise httpx.ConnectError('secret fixture-token https://secret.example/?token=fixture-token')
            response = httpx.Response(503, request=httpx.Request('POST', primary.url))
            raise httpx.HTTPStatusError('fixture-token', request=response.request, response=response)
        return '{"ok":true}'
    monkeypatch.setattr('ati_shared_sdk.llm.service._request_chat_completion', request)
    result = await service.run(module='test_module', variables={}, request_id='logical-1', max_attempts=99)
    assert result.ok
    assert [p for p, _ in calls] == ['primary', 'backup']
    assert calls[0][1] == calls[1][1]
    assert disabled == ['primary']
    alerts = [e for e in events if e['event'] == 'cloud.llm.provider_5xx']
    assert len(alerts) == 1 and alerts[0]['requestId'] == 'logical-1'
    assert 'fixture-token' not in str(events)


@pytest.mark.asyncio
async def test_rate_limit_wait_can_be_cancelled_without_all_failed_alert(monkeypatch):
    service = _test_llm_service(LlmProviderConfig(url='https://fixture'))
    waiting = asyncio.Event()
    alerts = []
    async def notify(payload): alerts.append(payload)
    service._upstream_5xx_notifier = notify
    async def request(**kwargs):
        raise LlmProviderRateLimitError('slow down', provider='fixture', retry_after=60)
    async def wait(seconds):
        assert seconds > 0
        waiting.set()
        await asyncio.Event().wait()
    monkeypatch.setattr('ati_shared_sdk.llm.service._request_chat_completion', request)
    monkeypatch.setattr('ati_shared_sdk.llm.service.asyncio.sleep', wait)
    task = asyncio.create_task(service.run(module='test_module', variables={}))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not alerts


def test_retry_after_supports_http_date_and_nonzero_minimum():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime
    from ati_shared_sdk.llm.service import _retry_after_from_payload
    response = httpx.Response(429, headers={'Retry-After': format_datetime(datetime.now(UTC) + timedelta(seconds=120))})
    assert 119 <= _retry_after_from_payload({}, response=response) <= 120
    assert _retry_after_from_payload({'retry_after': 0.1}) == 1
    assert _retry_after_from_payload({'retry_after': -1}) == 1


@pytest.mark.asyncio
async def test_external_total_deadline_cancels_scheduled_rate_limit_wait(monkeypatch):
    service = _test_llm_service(LlmProviderConfig(url='https://fixture'))
    calls, alerts = [], []
    async def notify(payload): alerts.append(payload)
    service._upstream_5xx_notifier = notify
    async def request(**kwargs):
        calls.append('call')
        raise LlmProviderRateLimitError('slow down', provider='fixture', retry_after=60)
    monkeypatch.setattr('ati_shared_sdk.llm.service._request_chat_completion', request)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await service.run(module='test_module', variables={}, timeout_seconds=300)
    assert calls == ['call']
    assert not alerts


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['disable', 'credentials'])
async def test_429_wait_revalidates_admin_edits_before_next_dispatch(monkeypatch, change):
    from dataclasses import replace
    original = LlmProviderConfig(url='https://fixture')
    current = [original]
    service = _test_llm_service(original)
    service._config_store.list_providers = lambda: current
    calls = []
    async def request(**kwargs):
        calls.append(kwargs['config'])
        raise LlmProviderRateLimitError('slow down', provider='fixture', retry_after=1)
    async def wait(seconds):
        current[:] = [replace(original, enabled=False) if change == 'disable'
                      else replace(original, token='replacement-fixture')]
    monkeypatch.setattr('ati_shared_sdk.llm.service._request_chat_completion', request)
    monkeypatch.setattr('ati_shared_sdk.llm.service.asyncio.sleep', wait)
    result = await service.run(module='test_module', variables={})
    assert not result.ok
    assert 'AI_PROVIDER_CHANGED_RETRY_REQUIRED' in result.error
    assert calls == [original]
