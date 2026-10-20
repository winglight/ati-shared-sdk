from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ati_shared_sdk.llm.governor import LlmRequestPermit, llm_request_context
from ati_shared_sdk.llm.service import (
    LlmPromptTemplate,
    LlmProviderConfig,
    LlmProviderRateLimitError,
    LlmService,
)


async def _noop() -> None:
    pass


def _service(*, provider_id: str = "primary") -> LlmService:
    config = LlmProviderConfig(
        provider_id=provider_id,
        url="https://private.example/v1?token=secret",
        token="secret-api-key",
    )
    return LlmService(
        config_store=SimpleNamespace(refresh=_noop, get_config=lambda: config),
        template_store=SimpleNamespace(
            refresh=_noop,
            find_template=lambda *_: LlmPromptTemplate(
                id="fixture", module="test", name="Test", template="private prompt"
            ),
        ),
        log_store=SimpleNamespace(log_request=lambda **_: "log"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("async_observer", [False, True])
async def test_dispatch_reports_only_safe_fields(monkeypatch, async_observer):
    events = []

    async def observe(payload):
        events.append(dict(payload))

    async def request(**_):
        assert len(events) == 2
        return '{"private_response": true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    with llm_request_context(
        priority="background", observer=observe if async_observer else events.append
    ):
        result = await _service().run(
            module="test", variables={"private": "value"}, request_id="request-1"
        )

    assert result.ok
    assert events == [{
        "status": "LLM_RUNNING", "reason": "request_preflight",
        "module": "test", "requestId": "request-1",
    }, {
        "status": "LLM_RUNNING", "reason": "request_dispatch",
        "module": "test", "requestId": "request-1", "providerId": "primary",
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize("governor_fallback", [False, True])
async def test_process_lock_wait_is_visible_before_dispatch(monkeypatch, governor_fallback):
    service = _service(provider_id="web-ai" if governor_fallback else "primary")
    if governor_fallback:
        async def acquire(**_):
            return None
        service.set_request_governor(SimpleNamespace(acquire=acquire))
    waiting = asyncio.Event()
    events, requests = [], []

    def observe(payload):
        events.append(dict(payload))
        if payload["status"] == "WAITING_FOR_LLM_SLOT":
            waiting.set()

    async def request(**_):
        requests.append("dispatched")
        return '{"ok":true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    await service._run_lock.acquire()
    with llm_request_context(priority="background", observer=observe):
        task = asyncio.create_task(service.run(module="test", variables={}, request_id="queued"))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert requests == []
        assert events[-1]["reason"] == "process_lock"
        assert events[-1]["requestId"] == "queued"
        assert ("providerId" in events[-1]) is governor_fallback
    finally:
        service._run_lock.release()
    assert (await asyncio.wait_for(task, 1)).ok
    assert [event["status"] for event in events] == (
        (["LLM_RUNNING"] if governor_fallback else [])
        + ["WAITING_FOR_LLM_SLOT", "LLM_RUNNING", "LLM_RUNNING"]
    )
    assert [event["reason"] for event in events[-2:]] == ["request_preflight", "request_dispatch"]
    assert requests == ["dispatched"]
    assert not service._run_lock.locked()


@pytest.mark.asyncio
async def test_canceling_process_lock_wait_does_not_release_another_owner(monkeypatch):
    service = _service()
    waiting = asyncio.Event()

    def observe(_):
        waiting.set()

    async def no_request(**_):
        raise AssertionError("Waiting request must not dispatch")

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", no_request)
    await service._run_lock.acquire()
    with llm_request_context(priority="background", observer=observe):
        task = asyncio.create_task(service.run(module="test", variables={}))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service._run_lock.locked()
    finally:
        service._run_lock.release()


@pytest.mark.asyncio
async def test_rate_limit_reports_next_time_then_resumes_same_request(monkeypatch):
    service = _service()
    events, calls, waits = [], [], []

    async def request(**_):
        calls.append("dispatched")
        if len(calls) == 1:
            raise LlmProviderRateLimitError(
                "private provider error https://private.example secret",
                provider="private", retry_after=60,
            )
        return '{"ok":true}'

    async def wait(seconds):
        waits.append(seconds)
        assert events[-1]["status"] == "THROTTLED"

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", wait)
    before = datetime.now(UTC).timestamp()
    with llm_request_context(priority="background", observer=events.append):
        result = await service.run(module="test", variables={}, request_id="request-1")
    after = datetime.now(UTC).timestamp()

    assert result.ok
    assert [event["status"] for event in events] == [
        "LLM_RUNNING", "LLM_RUNNING", "THROTTLED", "LLM_RUNNING", "LLM_RUNNING"
    ]
    throttled = events[2]
    assert throttled["reason"] == "rate_limited"
    next_allowed = datetime.fromisoformat(throttled["nextAllowedAt"]).timestamp()
    assert before + 60 <= next_allowed <= after + 60
    assert set(throttled) == {
        "status", "reason", "module", "requestId", "providerId", "nextAllowedAt"
    }
    assert all(event["requestId"] == "request-1" for event in events)
    assert "private" not in str(events) and "secret" not in str(events)
    assert waits == pytest.approx([60], abs=0.1)
    assert calls == ["dispatched", "dispatched"]


@pytest.mark.asyncio
async def test_canceling_observed_rate_limit_wait_does_not_retry_or_alert(monkeypatch):
    service = _service()
    events, calls, alerts = [], [], []
    waiting = asyncio.Event()

    async def notify(payload):
        alerts.append(payload)

    async def request(**_):
        calls.append("dispatched")
        raise LlmProviderRateLimitError("slow down", provider="test", retry_after=60)

    async def wait(_):
        waiting.set()
        await asyncio.Event().wait()

    service._upstream_5xx_notifier = notify
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", wait)
    with llm_request_context(priority="background", observer=events.append):
        task = asyncio.create_task(service.run(module="test", variables={}))
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [event["status"] for event in events] == ["LLM_RUNNING", "LLM_RUNNING", "THROTTLED"]
    assert len(calls) == 1
    assert alerts == []
    assert not service._run_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["sync", "async", "timeout", "self_cancel"])
async def test_broken_observer_cannot_fail_retry_or_disable_provider(monkeypatch, failure):
    service = _service()
    calls = []
    observer_finished = asyncio.Event()

    def sync_observer(_):
        raise RuntimeError("private exception must not reach provider errors")

    async def async_observer(_):
        try:
            if failure == "timeout":
                await asyncio.Event().wait()
            if failure == "self_cancel":
                raise asyncio.CancelledError()
            raise RuntimeError("private exception must not reach provider errors")
        finally:
            observer_finished.set()

    async def request(**_):
        calls.append("dispatched")
        return '{"ok":true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service._LLM_STATE_OBSERVER_TIMEOUT_SECONDS", 0.01)
    with llm_request_context(
        priority="background", observer=sync_observer if failure == "sync" else async_observer
    ):
        result = await asyncio.wait_for(service.run(module="test", variables={}), 0.5)
    assert result.ok
    assert calls == ["dispatched"]
    assert result.request_payload["providerAttempts"] == [
        {"providerId": "primary", "attempt": 1, "ok": True}
    ]
    assert service.runtime_status()["providers"][0]["consecutiveFailures"] == 0
    if failure != "sync":
        await asyncio.wait_for(observer_finished.wait(), 0.5)


@pytest.mark.asyncio
async def test_observer_ignoring_cancellation_cannot_retain_request_slot(monkeypatch):
    service = _service()
    finish_observer, observer_finished = asyncio.Event(), asyncio.Event()

    async def observer(payload):
        if payload["reason"] != "request_dispatch":
            return
        try:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await finish_observer.wait()
        finally:
            observer_finished.set()

    async def request(**_):
        return '{"ok":true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service._LLM_STATE_OBSERVER_TIMEOUT_SECONDS", 0.01)
    try:
        with llm_request_context(priority="background", observer=observer):
            result = await asyncio.wait_for(service.run(module="test", variables={}), 0.5)
        assert result.ok
        assert not service._run_lock.locked()
    finally:
        finish_observer.set()
        await asyncio.wait_for(observer_finished.wait(), 0.5)


@pytest.mark.asyncio
@pytest.mark.parametrize("governed", [False, True])
async def test_owner_cancellation_during_observation_prevents_dispatch(monkeypatch, governed):
    service = _service(provider_id="web-ai" if governed else "primary")
    observer_started, observer_finished = asyncio.Event(), asyncio.Event()
    logs, releases = [], []
    service._log_store.log_request = lambda **kwargs: logs.append(kwargs)

    async def observer(payload):
        if payload["reason"] != "request_dispatch":
            return
        observer_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            observer_finished.set()

    async def no_request(**_):
        raise AssertionError("Canceled observation must not dispatch")

    if governed:
        async def acquire(**kwargs):
            assert kwargs["observer"] is observer
            assert kwargs["priority"] == "background"
            return LlmRequestPermit("web-ai", "permit", "scope", 1)

        async def release(permit, **kwargs):
            assert kwargs["observer"] is observer
            assert permit.token == "permit"
            releases.append(kwargs["outcome"])

        service.set_request_governor(SimpleNamespace(acquire=acquire, release=release))

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", no_request)
    with llm_request_context(priority="background", observer=observer):
        task = asyncio.create_task(service.run(module="test", variables={}))
    await asyncio.wait_for(observer_started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(observer_finished.wait(), 1)
    assert not service._run_lock.locked()
    assert len(logs) == 1
    assert logs[0]["error"] == "AI_REQUEST_CANCELLED"
    assert logs[0]["request_payload"]["dispatchStarted"] is False
    assert releases == (["canceled"] if governed else [])


@pytest.mark.asyncio
async def test_observation_time_does_not_consume_upstream_execution_budget(monkeypatch):
    async def observer(_):
        await asyncio.sleep(0.6)

    async def request(**_):
        await asyncio.sleep(0.6)
        return '{"ok":true}'

    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    with llm_request_context(priority="background", observer=observer):
        result = await _service().run(module="test", variables={}, timeout_seconds=1)
    assert result.ok


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_kind", ["process_lock", "rate_limit", "governor", "fallback_lock"])
async def test_scheduler_exit_resumes_active_before_preflight_can_hang(monkeypatch, wait_kind):
    governed = wait_kind in {"governor", "fallback_lock"}
    service = _service(provider_id="web-ai" if governed else "primary")
    waiting, resume_scheduler, preflight_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events, calls, releases = [], [], []
    refresh_count = 0

    def observe(payload):
        events.append(dict(payload))
        if payload["status"] in {"WAITING_FOR_LLM_SLOT", "THROTTLED"}:
            waiting.set()

    async def refresh():
        nonlocal refresh_count
        refresh_count += 1
        # Initial process locking precedes all initialization; other scheduler
        # waits precede the dispatch refresh (or the second dispatch for 429).
        if refresh_count == (1 if wait_kind == "process_lock" else 3):
            preflight_started.set()
            await asyncio.Event().wait()

    async def acquire(**kwargs):
        if wait_kind == "governor":
            kwargs["observer"]({
                "status": "WAITING_FOR_LLM_SLOT", "reason": "account_limit",
                "module": kwargs["module"], "requestId": kwargs["request_id"],
            })
            await resume_scheduler.wait()
            return LlmRequestPermit("web-ai", "permit", "scope", 1)
        return None

    async def release(_permit, **kwargs):
        releases.append(kwargs["outcome"])

    async def request(**_):
        calls.append("dispatched")
        assert wait_kind == "rate_limit" and len(calls) == 1
        raise LlmProviderRateLimitError("slow down", provider="test", retry_after=60)

    async def sleep(_):
        await resume_scheduler.wait()

    service._config_store.refresh = refresh
    if governed:
        service.set_request_governor(SimpleNamespace(acquire=acquire, release=release))
    if wait_kind == "rate_limit":
        monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", sleep)
    lock_owned_by_test = wait_kind in {"process_lock", "fallback_lock"}
    if lock_owned_by_test:
        await service._run_lock.acquire()
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    with llm_request_context(priority="background", observer=observe):
        task = asyncio.create_task(service.run(module="test", variables={}, request_id="waiting"))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert events[-1]["status"] in {"WAITING_FOR_LLM_SLOT", "THROTTLED"}
        if lock_owned_by_test:
            service._run_lock.release()
            lock_owned_by_test = False
        resume_scheduler.set()
        await asyncio.wait_for(preflight_started.wait(), 1)
        assert events[-1]["status"] == "LLM_RUNNING"
        assert events[-1]["reason"] == "request_preflight"
        assert events[-1]["requestId"] == "waiting"
        assert not task.done()
    finally:
        if lock_owned_by_test:
            service._run_lock.release()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not service._run_lock.locked()
    assert len(calls) == (1 if wait_kind == "rate_limit" else 0)
    assert releases == (["canceled"] if wait_kind == "governor" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_kind", ["rate_limit", "governor", "fallback_lock"])
async def test_scheduler_exit_observation_does_not_consume_execution_budget(monkeypatch, wait_kind):
    service = _service(provider_id="primary" if wait_kind == "rate_limit" else "web-ai")
    clock, calls, preflights = [0.0], [], []

    def observe(payload):
        # Advance the SDK execution clock without delaying the test. Every
        # observation exceeds the entire upstream budget by itself.
        clock[0] += 2
        if payload["reason"] == "request_preflight":
            preflights.append(payload["reason"])

    async def acquire(**_):
        return (LlmRequestPermit("web-ai", "permit", "scope", 1)
                if wait_kind == "governor" else None)

    async def release(*_, **__):
        pass

    async def request(**_):
        calls.append("dispatched")
        if wait_kind == "rate_limit" and len(calls) == 1:
            raise LlmProviderRateLimitError("slow down", provider="test", retry_after=60)
        return '{"ok":true}'

    async def sleep(seconds):
        clock[0] += seconds

    if wait_kind != "rate_limit":
        service.set_request_governor(SimpleNamespace(acquire=acquire, release=release))
    monkeypatch.setattr("ati_shared_sdk.llm.service.time.perf_counter", lambda: clock[0])
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", sleep)
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    with llm_request_context(priority="background", observer=observe):
        result = await service.run(module="test", variables={}, timeout_seconds=1)

    assert result.ok
    assert len(calls) == (2 if wait_kind == "rate_limit" else 1)
    assert len(preflights) == (1 if wait_kind == "governor" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "canceled"])
@pytest.mark.parametrize("ignore_release_cancel", [False, True])
async def test_hung_permit_release_is_bounded_without_changing_outcome(
    monkeypatch, outcome, ignore_release_cancel
):
    service = _service(provider_id="web-ai")
    request_started, finish_release, release_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls, acquisitions, releases, logs, alerts = [], [], [], [], []

    async def acquire(**_):
        acquisitions.append("acquired")
        return LlmRequestPermit("web-ai", "permit", "scope", 1)

    async def release(permit, **kwargs):
        assert permit.token == "permit"
        releases.append(kwargs["outcome"])
        try:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if not ignore_release_cancel:
                    raise
                await finish_release.wait()
        finally:
            release_finished.set()

    async def request(**_):
        calls.append("dispatched")
        request_started.set()
        if outcome == "canceled":
            await asyncio.Event().wait()
        return '{"ok":true}'

    async def notify(payload):
        alerts.append(payload)

    service.set_request_governor(
        SimpleNamespace(acquire=acquire, release=release, policy_payload=lambda: {})
    )
    service._log_store.log_request = lambda **kwargs: logs.append(kwargs)
    service._upstream_5xx_notifier = notify
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service._LLM_PERMIT_RELEASE_TIMEOUT_SECONDS", 0.01)
    task = asyncio.create_task(service.run(module="test", variables={}))
    try:
        await asyncio.wait_for(request_started.wait(), 0.5)
        if outcome == "canceled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.5)
            assert logs[0]["error"] == "AI_REQUEST_CANCELLED"
        else:
            result = await asyncio.wait_for(task, 0.5)
            assert result.ok
            assert result.json_payload == {"ok": True}
            assert result.request_payload["providerAttempts"] == [
                {"providerId": "web-ai", "attempt": 1, "ok": True}
            ]
            assert logs[0]["error"] is None
        assert acquisitions == ["acquired"]
        assert calls == ["dispatched"]
        assert releases == [outcome]
        assert service.runtime_status()["providers"][0]["consecutiveFailures"] == 0
        assert alerts == []
        assert not service._run_lock.locked()
    finally:
        finish_release.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.wait_for(release_finished.wait(), 0.5)
