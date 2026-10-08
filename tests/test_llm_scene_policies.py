from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm.policies import LlmAiPolicy, LlmRoutingSubject, current_llm_routing_subject, llm_routing_context
from ati_shared_sdk.llm.service import (
    LlmFailoverPolicy, LlmPromptTemplate, LlmProviderConfig, LlmProviderConfigStore,
    LlmProviderRegistry, LlmService, _build_chat_request_payload, _request_chat_completion_once,
)


def test_provider_migration_and_roundtrip_preserve_settings():
    legacy = LlmProviderConfig.from_payload({"providerId": "existing", "model": "paid"})
    assert legacy.level == "L2" and legacy.stream is True
    provider = replace(legacy, level="L1", capability_group="vision", stream=False,
        max_output_tokens=512, temperature=0.2, account_key="account", concurrency_limit=2, output_mode="json_object")
    assert LlmProviderConfig.from_payload(provider.to_payload()) == provider
    assert LlmProviderRegistry((provider,)).normalized().providers == (provider,)
    with pytest.raises(ValueError, match="L1 or L2"):
        LlmProviderConfig.from_payload({"level": "L3"})


def test_one_strategy_scene_contains_both_stages_and_aliases():
    policy = LlmAiPolicy(routing_enabled=True)
    assert len(policy.scenes) == 24
    assert policy.resolve("studio_options_recommendation")[0].scene_id == "options.recommend"
    assert policy.resolve("studio_options_validity_review")[0].scene_id == "options.review"
    scene, prepare = policy.resolve("agents_strategy_studio_v2_intent_with_algorithm")
    generate_scene, generate = policy.resolve("strategy_audit_workflow_generation")
    assert scene == generate_scene and prepare.level == "L1" and generate.level == "L2"
    assert policy.resolve("strategy_research_workflow")[0] == scene
    assert policy.resolve("strategy_audit_scope_planning") == (scene, prepare)
    assert LlmAiPolicy.from_payload(policy.to_payload()) == policy
    assert policy.resolve("news", "news-sentiment-default")[1].level == "L1"
    assert policy.resolve("news", "news-llm-trade-default")[1].level == "L2"
    with pytest.raises(ValueError, match="UNREGISTERED"):
        policy.resolve("news")


def test_persisted_pre_scope_policy_keeps_prepare_settings_and_disabled_state():
    policy = LlmAiPolicy(routing_enabled=True)
    payload = policy.to_payload()
    for scene in payload["scenes"]:
        for stage in scene["stages"]:
            stage["modules"] = [module for module in stage["modules"] if module != "strategy_audit_scope_planning"]
            if stage["stageId"] == "prepare":
                stage["stream"] = False
    old = LlmAiPolicy.from_payload(payload)
    assert old.resolve("strategy_audit_scope_planning") == old.resolve("strategy_audit_definition_completion")
    payload["scenes"][0]["enabled"] = False
    with pytest.raises(ValueError, match="AI_SCENE_DISABLED"):
        LlmAiPolicy.from_payload(payload).resolve("strategy_audit_scope_planning")


@pytest.mark.parametrize("membership,admin,expected", [
    ("free", False, "L1"), ("guest", False, "L1"), ("trial", False, "L1"), ("trialing", False, "L1"), ("research", False, "L2"), ("pro", False, "L2"), ("free", True, "L2")])
def test_membership_cap_after_stage_selection(membership, admin, expected):
    policy = LlmAiPolicy(routing_enabled=True, free_members_l1_only=True)
    providers = [LlmProviderConfig(provider_id="paid", priority=0), LlmProviderConfig(provider_id="free", level="L1", priority=100)]
    subject = LlmRoutingSubject("tenant", "user", membership, admin)
    result, _, _, level = policy.candidates(providers, "strategy_audit_workflow_generation", None, subject)
    assert level == expected and {p.level for p in result} == {expected}
    assert policy.candidates(providers, "agents_strategy_studio_v2_intent", None, subject)[3] == "L1"


def test_vision_and_missing_subject_fail_closed():
    policy = LlmAiPolicy(free_members_l1_only=True)
    vision = LlmProviderConfig(capability_group="vision")
    with pytest.raises(ValueError, match="AI_SUBJECT_REQUIRED"):
        policy.candidates([vision], "strategy_image_evidence_extract", None, None)
    with pytest.raises(ValueError, match="AI_LEVEL_UNAVAILABLE: L1/vision"):
        policy.candidates([vision], "strategy_image_evidence_extract", None, LlmRoutingSubject("tenant", "user", "free"))


def test_context_resets_after_failure():
    subject = LlmRoutingSubject("tenant", "user", "free")
    with pytest.raises(RuntimeError):
        with llm_routing_context(subject):
            assert current_llm_routing_subject() == subject
            raise RuntimeError("cancelled")
    assert current_llm_routing_subject() is None


@pytest.mark.asyncio
async def test_failed_l1_never_dispatches_active_l2_with_failover(monkeypatch):
    providers = [LlmProviderConfig(provider_id="paid", url="https://paid/v1"), LlmProviderConfig(provider_id="free", level="L1", url="https://free/v1")]
    calls = []
    async def noop(): pass
    async def request(**kwargs):
        config = kwargs["config"]
        calls.append(config.provider_id)
        response = httpx.Response(402, request=httpx.Request("POST", config.url))
        raise httpx.HTTPStatusError("quota exhausted", request=response.request, response=response)
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(refresh=noop, get_config=lambda: providers[0], list_providers=lambda: providers,
            get_active_provider_id=lambda: "paid", get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
            get_ai_policy=lambda: LlmAiPolicy(free_members_l1_only=True)),
        template_store=SimpleNamespace(refresh=noop, find_template=lambda *args: LlmPromptTemplate("test", "strategy_audit_workflow_generation", "Test", "Generate")),
        log_store=SimpleNamespace(log_request=lambda **kwargs: "log-1"))
    with llm_routing_context(LlmRoutingSubject("tenant", "user", "free")):
        result = await service.run(module="strategy_audit_workflow_generation", variables={"membership": "pro", "level": "L2"}, max_attempts=1)
    assert not result.ok and calls == ["free"]
    assert result.request_payload["effectiveLevel"] == "L1"


@pytest.mark.asyncio
async def test_dispatch_resolver_overrides_stale_paid_context_before_model_call(monkeypatch):
    providers = [LlmProviderConfig(provider_id="paid", url="https://paid/v1"),
                 LlmProviderConfig(provider_id="free", level="L1", url="https://free/v1")]
    events = []
    async def noop(): pass
    async def resolve():
        events.append("identity")
        return LlmRoutingSubject("tenant", "user", "trial", is_trial=True)
    async def request(**kwargs):
        events.append(kwargs["config"].provider_id)
        raise RuntimeError("transport unavailable")
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(refresh=noop, get_config=lambda: providers[0],
            list_providers=lambda: providers, get_active_provider_id=lambda: "paid",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
            get_ai_policy=lambda: LlmAiPolicy(free_members_l1_only=True)),
        template_store=SimpleNamespace(refresh=noop, find_template=lambda *args:
            LlmPromptTemplate("test", "strategy_audit_workflow_generation", "Test", "Generate")),
        log_store=SimpleNamespace(log_request=lambda **kwargs: "log"))
    with llm_routing_context(LlmRoutingSubject("tenant", "user", "pro")):
        result = await service.run(module="strategy_audit_workflow_generation", variables={},
                                   max_attempts=1, routing_subject_resolver=resolve)
    assert not result.ok
    assert events == ["identity", "identity", "free"]
    assert result.request_payload["effectiveLevel"] == "L1"

    events.clear()
    async def missing():
        raise ValueError("AI_SUBJECT_UNAVAILABLE")
    result = await service.run(module="strategy_audit_workflow_generation", variables={},
                               routing_subject_resolver=missing)
    assert not result.ok and result.error == "AI_SUBJECT_UNAVAILABLE"
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change,code", [
    ("membership", "AI_MEMBERSHIP_CHANGED_RETRY_REQUIRED"),
    ("policy", "AI_POLICY_CHANGED_RETRY_REQUIRED"),
    ("provider", "AI_PROVIDER_CHANGED_RETRY_REQUIRED")])
async def test_queue_invalidates_frozen_route_without_dispatch_or_failover(monkeypatch, change, code):
    providers = [LlmProviderConfig(provider_id="paid", url="https://paid/v1"),
                 LlmProviderConfig(provider_id="free", level="L1", url="https://free/v1")]
    policy = [LlmAiPolicy(free_members_l1_only=True)]
    subject = [LlmRoutingSubject("tenant", "user", "pro")]
    calls, releases = [], []
    async def noop(): pass
    async def resolve(): return subject[0]
    async def request(**kwargs):
        calls.append(kwargs["config"].provider_id)
        return '{"ok": true}'
    class Governor:
        async def acquire(self, **kwargs):
            if change == "membership":
                subject[0] = LlmRoutingSubject("tenant", "user", "trial", is_trial=True)
            elif change == "policy":
                policy[0] = replace(policy[0], version=policy[0].version + 1)
            else:
                providers[0] = replace(providers[0], model="changed-model")
            return SimpleNamespace(provider_id=kwargs["provider_id"])
        async def release(self, permit, **kwargs):
            releases.append(kwargs["outcome"])
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    service = LlmService(
        config_store=SimpleNamespace(refresh=noop, get_config=lambda: providers[0],
            list_providers=lambda: providers, get_active_provider_id=lambda: "paid",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=True), get_ai_policy=lambda: policy[0]),
        template_store=SimpleNamespace(refresh=noop, find_template=lambda *args:
            LlmPromptTemplate("test", "strategy_audit_workflow_generation", "Test", "Generate")),
        log_store=SimpleNamespace(log_request=lambda **kwargs: "log"), request_governor=Governor())
    result = await service.run(module="strategy_audit_workflow_generation", variables={},
                               routing_subject_resolver=resolve)
    assert not result.ok and code in result.error
    assert calls == [] and releases == ["canceled"]
    assert result.request_payload["providerAttempts"] == []
    assert service._provider_states["paid"].status == "closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts", [1, 2])
async def test_membership_downgrade_after_failure_blocks_retry_and_failover(monkeypatch, attempts):
    providers = [LlmProviderConfig(provider_id="paid-a", url="https://paid-a/v1"),
                 LlmProviderConfig(provider_id="paid-b", url="https://paid-b/v1"),
                 LlmProviderConfig(provider_id="free", level="L1", url="https://free/v1")]
    subject = [LlmRoutingSubject("tenant", "user", "pro")]
    calls = []
    async def noop(): pass
    async def resolve(): return subject[0]
    async def request(**kwargs):
        calls.append(kwargs["config"].provider_id)
        subject[0] = LlmRoutingSubject("tenant", "user", "trial", is_trial=True)
        response = httpx.Response(503, request=httpx.Request("POST", kwargs["config"].url))
        raise httpx.HTTPStatusError("temporarily unavailable", request=response.request, response=response)
    monkeypatch.setattr("ati_shared_sdk.llm.service._request_chat_completion", request)
    monkeypatch.setattr("ati_shared_sdk.llm.service._llm_request_retry_delay", lambda *args, **kwargs: 0)
    service = LlmService(
        config_store=SimpleNamespace(refresh=noop, get_config=lambda: providers[0],
            list_providers=lambda: providers, get_active_provider_id=lambda: "paid-a",
            get_failover_policy=lambda: LlmFailoverPolicy(enabled=True),
            get_ai_policy=lambda: LlmAiPolicy(free_members_l1_only=True)),
        template_store=SimpleNamespace(refresh=noop, find_template=lambda *args:
            LlmPromptTemplate("test", "strategy_audit_workflow_generation", "Test", "Generate")),
        log_store=SimpleNamespace(log_request=lambda **kwargs: "log"))
    result = await service.run(module="strategy_audit_workflow_generation", variables={},
                               max_attempts=attempts, routing_subject_resolver=resolve)
    assert not result.ok and "AI_MEMBERSHIP_CHANGED_RETRY_REQUIRED" in result.error
    assert calls == ["paid-a"]


@pytest.mark.asyncio
async def test_policy_survives_other_config_saves(tmp_path):
    class Repository:
        payload = None
        async def load(self): return (self.payload, "now") if self.payload else None
        async def save(self, payload):
            self.payload = payload
            return "now"
    store = LlmProviderConfigStore(tmp_path / "unused", repository=Repository())
    await store.initialize()
    await store.save_provider(LlmProviderConfig(provider_id="l1", level="L1", url="http://local"))
    await store.save_ai_policy(LlmAiPolicy(free_members_l1_only=True), expected_version=1)
    await store.save_failover_policy(LlmFailoverPolicy(enabled=True))
    await store.save_provider(replace(store.list_providers()[0], stream=False))
    await store.refresh()
    assert store.get_ai_policy().free_members_l1_only and store.get_ai_policy().version == 2
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        await store.save_ai_policy(LlmAiPolicy(), expected_version=1)


def test_vision_content_and_request_options():
    image = {"name": "chart.png", "mime_type": "image/png", "data": "data:image/png;base64,aGVsbG8="}
    config = LlmProviderConfig(provider="openai_compatible", capability_group="vision", stream=False, max_output_tokens=1024, output_mode="json_object", temperature=0.1)
    payload = _build_chat_request_payload(config=config, prompt="Visible facts", attachments=[image])
    assert payload["stream"] is False and payload["max_tokens"] == 1024
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["messages"][0]["content"] == [{"type": "text", "text": "Visible facts"}, {"type": "image_url", "image_url": {"url": image["data"]}}]
    with pytest.raises(ValueError, match="vision"):
        _build_chat_request_payload(config=replace(config, capability_group="text"), prompt="Extract", attachments=[image])


@pytest.mark.asyncio
async def test_nonstream_complete_json_and_real_usage(monkeypatch):
    real_client = httpx.AsyncClient
    observed = []
    def transport(request):
        import json
        observed.append(json.loads(request.content))
        return httpx.Response(200, text=json.dumps({"choices": [{"message": {"content": '{"ok":true}', "reasoning_content": "private thoughts"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}}, indent=2))
    monkeypatch.setattr("ati_shared_sdk.llm.service.httpx.AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs))
    text, usage = await _request_chat_completion_once(config=LlmProviderConfig(provider="openai_compatible", url="https://provider/v1", stream=False), prompt="Hello")
    assert text == '{"ok":true}' and usage["totalTokens"] == 7 and observed[0]["stream"] is False


def test_paid_plan_trial_and_unauthenticated_subject_are_l1_restricted():
    assert LlmRoutingSubject("public-cloud", "guest", "research", is_authenticated=False).is_free
    assert LlmRoutingSubject("tenant", "trial-user", "pro", is_trial=True).is_free
    assert not LlmRoutingSubject("tenant", "paid-user", "pro").is_free


@pytest.mark.asyncio
async def test_database_policy_compare_and_swap_preserves_concurrent_provider_save():
    import json
    import sqlite3
    from ati_shared_sdk.llm.service import LlmProviderConfigRepository
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE config(config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT, updated_at TEXT DEFAULT 'now')")
    class Repository(LlmProviderConfigRepository):
        def __init__(self): pass
        async def execute(self, query, params): return connection.execute(query, params)
        async def fetch_one(self, query, params):
            cursor = connection.execute(query, params)
            row = cursor.fetchone()
            return dict(zip([column[0] for column in cursor.description], row)) if row else None
    repo = Repository()
    await repo.save({"providers": [{"providerId": "paid"}], "aiPolicy": LlmAiPolicy().to_payload()})
    stale_payload = (await repo.load())[0]
    await repo.save_ai_policy(LlmAiPolicy(version=2, free_members_l1_only=True), expected_version=1)
    stale_payload["providers"].append({"providerId": "new"})
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        await repo.save(stale_payload)
    refreshed = (await repo.load())[0]
    refreshed["providers"].append({"providerId": "new"})
    await repo.save(refreshed)
    loaded = (await repo.load())[0]
    assert loaded["aiPolicy"]["version"] == 2 and loaded["aiPolicy"]["freeMembersL1Only"]
    assert len(loaded["providers"]) == 2
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        await repo.save_ai_policy(LlmAiPolicy(version=2), expected_version=1)
    connection.close()
