import asyncio
from datetime import datetime, timezone, timedelta

import httpx
import pytest

from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_discovery import resolve_audit_endpoint
from ati_shared_sdk.common.discovery import ServiceInstance


def instance(host='collector-a', path='/watchdog/collect/events'):
    return ServiceInstance(name='audit-collector', url=f'http://{host}:8110', status='online', updated_at=datetime.now(timezone.utc).isoformat(), metadata={'audit_collector': {'version': 1, 'events_path': path}})


class Discovery:
    def __init__(self):
        self.instance = instance()
        self.calls = 0
    async def get_service(self, name):
        self.calls += 1
        assert name == 'audit-collector'
        return self.instance


def test_standalone_runtime_posts_to_the_direct_audit_ingestion_url():
    ingest_url = "http://audit-service:8109/audit/events/ingest"
    reporter = build_audit_reporter_from_env(
        {"AUDIT_INGEST_URL": ingest_url}, service="risk"
    )

    assert reporter.enabled
    assert reporter._endpoint == ingest_url


@pytest.mark.parametrize('key', ['AUDIT_COLLECTOR_URL', 'SERVICE_WATCHDOG_COLLECTOR_URL'])
def test_explicit_destination_wins_over_discovery(key):
    discovery = Discovery()
    reporter = build_audit_reporter_from_env({key: 'http://custom:8110'}, service='risk', discovery_provider=lambda: discovery)
    assert reporter.enabled
    assert reporter._endpoint == 'http://custom:8110/watchdog/collect/events'
    assert discovery.calls == 0


@pytest.mark.parametrize('disabled', ['0', 'false', 'off'])
def test_discovery_does_not_override_explicit_disable(disabled):
    discovery = Discovery()
    reporter = build_audit_reporter_from_env({'AUDIT_COLLECTOR_ENABLED': disabled}, service='risk', discovery_provider=lambda: discovery)
    assert not reporter.enabled
    assert reporter.emit_nowait(event_name='risk.test', stage='risk') is None
    assert discovery.calls == 0


def test_unconfigured_cloud_consumer_stays_opt_in():
    assert build_audit_reporter_from_env({}, service='cloud') is None


@pytest.mark.parametrize('path', ['https://external.example/steal', '//external.example/steal', '/\\external.example', '/ok?token=x', '/ok#fragment', '/ok\nother'])
def test_registry_endpoint_path_cannot_change_origin(path):
    assert resolve_audit_endpoint(instance(path=path), 'audit_collector', 'events_path') is None


def test_unknown_contract_and_offline_registration_are_not_used():
    value = instance()
    value.metadata['audit_collector']['version'] = 2
    assert resolve_audit_endpoint(value, 'audit_collector', 'events_path') is None
    value = instance()
    value.status = 'offline'
    assert resolve_audit_endpoint(value, 'audit_collector', 'events_path') is None


def test_discovery_startup_cache_and_endpoint_replacement(monkeypatch, caplog):
    async def run():
        discovery = Discovery()
        discovery.instance = None
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200)
        now = [100.0]
        monkeypatch.setattr('ati_shared_sdk.common.discovery.monotonic', lambda: now[0])
        reporter = build_audit_reporter_from_env({}, service='risk', discovery_provider=lambda: discovery)
        reporter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async def emit():
            assert reporter.emit_nowait(event_name='risk.test', stage='risk')
            await asyncio.gather(*reporter._pending)
        await emit()
        assert reporter.dropped_count == 1
        assert not calls
        discovery.instance = instance()
        now[0] += 6
        await emit()
        await emit()
        assert len(calls) == 2
        assert discovery.calls == 2
        discovery.instance = instance('collector-b')
        now[0] += 6
        await emit()
        assert str(calls[-1].url) == 'http://collector-b:8110/watchdog/collect/events'
        assert 'collector_not_registered' in caplog.text
        await reporter.aclose()
    asyncio.run(run())


def test_transport_failure_refreshes_discovery_without_replaying_event(monkeypatch):
    async def run():
        discovery = Discovery()
        now = [100.0]
        monkeypatch.setattr("ati_shared_sdk.common.discovery.monotonic", lambda: now[0])
        calls = []
        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                raise httpx.ConnectError('offline')
            return httpx.Response(200)
        reporter = build_audit_reporter_from_env({}, service='risk', discovery_provider=lambda: discovery)
        reporter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        await reporter._post_event({'event_id': 'one'})
        assert len(calls) == 1
        discovery.instance = instance('collector-b')
        now[0] += 6
        await reporter._post_event({'event_id': 'two'})
        assert str(calls[-1].url).startswith('http://collector-b:')
        assert reporter.dropped_count == 1
        await reporter.aclose()
    asyncio.run(run())


def test_discovery_timeout_is_bounded_and_warning_is_rate_limited(caplog):
    class Slow:
        async def get_service(self, name):
            await asyncio.sleep(10)
    async def run():
        reporter = build_audit_reporter_from_env({'AUDIT_COLLECTOR_TIMEOUT_SECONDS': '0.1'}, service='risk', discovery_provider=lambda: Slow())
        reporter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        await asyncio.wait_for(reporter._post_event({}), .5)
        await reporter._post_event({})
        assert reporter.dropped_count == 2
        assert len([r for r in caplog.records if 'Audit event delivery unavailable' in r.message]) == 1
        await reporter.aclose()
    asyncio.run(run())


def test_stale_missing_and_future_heartbeat_are_rejected():
    value = instance()
    for timestamp in [None, 'invalid', datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), (datetime.now(timezone.utc) - timedelta(seconds=91)).isoformat(), (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()]:
        value.updated_at = timestamp
        assert resolve_audit_endpoint(value, 'audit_collector', 'events_path') is None
    value.updated_at = datetime.now(timezone.utc).isoformat()
    assert resolve_audit_endpoint(value, 'audit_collector', 'events_path') is not None


@pytest.mark.parametrize('invalid', ['missing', 'offline', 'contract', 'expired'])
def test_cached_collector_is_invalidated_then_recovers(monkeypatch, invalid):
    async def run():
        now = [100.0]
        monkeypatch.setattr('ati_shared_sdk.common.discovery.monotonic', lambda: now[0])
        discovery = Discovery()
        reporter = build_audit_reporter_from_env({}, service='risk', discovery_provider=lambda: discovery)
        assert await reporter._resolver.resolve()
        if invalid == 'missing':
            discovery.instance = None
        elif invalid == 'offline':
            discovery.instance.status = 'offline'
        elif invalid == 'contract':
            discovery.instance.metadata['audit_collector']['version'] = 2
        else:
            discovery.instance.updated_at = (datetime.now(timezone.utc) - timedelta(seconds=100)).isoformat()
        now[0] += 6
        assert await reporter._resolver.resolve() is None
        assert reporter._resolver.current() is None
        discovery.instance = instance('replacement')
        now[0] += 6
        assert 'replacement' in await reporter._resolver.resolve()
    asyncio.run(run())


def test_general_service_resolver_retains_legacy_stale_policy(monkeypatch):
    from ati_shared_sdk.common.discovery import ServiceEndpointResolver
    async def run():
        now = [100.0]
        monkeypatch.setattr('ati_shared_sdk.common.discovery.monotonic', lambda: now[0])
        discovery = Discovery()
        resolver = ServiceEndpointResolver(discovery, 'audit-collector')
        assert await resolver.resolve() == 'http://collector-a:8110'
        discovery.instance = None
        now[0] += 6
        assert await resolver.resolve() == 'http://collector-a:8110'
    asyncio.run(run())


def test_pending_tasks_remain_bounded_during_discovery_outage():
    class Slow:
        async def get_service(self, name):
            await asyncio.sleep(10)
    async def run():
        reporter = build_audit_reporter_from_env({'AUDIT_COLLECTOR_MAX_PENDING': '10'}, service='risk', discovery_provider=lambda: Slow())
        reporter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        for _ in range(11):
            reporter.emit_nowait(event_name='risk.test', stage='risk')
        assert len(reporter._pending) == 10
        assert reporter.dropped_count == 1
        tasks = list(reporter._pending)
        await reporter.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(run())
