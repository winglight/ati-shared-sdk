import sqlite3
from dataclasses import replace

import pytest

from ati_shared_sdk.llm.policies import LlmAiPolicy, LlmScenePolicy, LlmStagePolicy
from ati_shared_sdk.llm.service import (
    LlmFailoverPolicy, LlmProviderConfig, LlmProviderConfigRepository,
    LlmProviderConfigStore,
)


@pytest.fixture
def repository():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE config(config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT, updated_at TEXT DEFAULT 'now')")

    class Repository(LlmProviderConfigRepository):
        def __init__(self): pass

        async def execute(self, query, params):
            return db.execute(query, params)

        async def fetch_one(self, query, params):
            cursor = db.execute(query, params)
            row = cursor.fetchone()
            return dict(zip([col[0] for col in cursor.description], row)) if row else None

    yield Repository()
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["edit", "delete", "activate", "order", "failover"])
async def test_stale_registry_write_is_rejected_without_changing_memory(repository, tmp_path, operation):
    first = LlmProviderConfigStore(tmp_path / "one", repository=repository)
    await first.initialize()
    await first.save_provider(LlmProviderConfig(provider_id="second", url="http://local"))
    stale = LlmProviderConfigStore(tmp_path / "two", repository=repository)
    await stale.initialize()
    original = stale.list_providers()
    original_active = stale.get_active_provider_id()
    original_failover = stale.get_failover_policy()
    version = stale.registry_version
    await first.save_provider(replace(first.list_providers()[0], name="Winner"))
    with pytest.raises(ValueError, match="AI_PROVIDER_VERSION_CONFLICT"):
        if operation == "edit":
            await stale.save_provider(replace(original[0], name="Lost"))
        elif operation == "delete":
            await stale.delete_provider("second")
        elif operation == "activate":
            await stale.save_provider(original[1], set_active=True)
        elif operation == "order":
            await stale.save_provider_registry(list(reversed(original)), active_provider_id=original_active)
        else:
            await stale.save_failover_policy(LlmFailoverPolicy(enabled=True))
    assert stale.list_providers() == original
    assert stale.get_active_provider_id() == original_active
    assert stale.get_failover_policy() == original_failover
    assert stale.registry_version == version
    await stale.refresh()
    assert stale.list_providers()[0].name == "Winner"
    assert stale.registry_version == version + 1


@pytest.mark.asyncio
async def test_policy_change_rejects_stale_registry_and_preserves_policy(repository, tmp_path):
    store = LlmProviderConfigStore(tmp_path / "unused", repository=repository)
    await store.initialize()
    await store.save_provider(LlmProviderConfig(provider_id="free", level="L1", url="http://local"))
    await repository.save_ai_policy(LlmAiPolicy(version=2, free_members_l1_only=True), expected_version=1)
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        await store.delete_provider("free")
    await store.refresh()
    assert store.get_ai_policy().free_members_l1_only
    assert any(item.provider_id == "free" for item in store.list_providers())


@pytest.mark.asyncio
async def test_registry_change_rejects_policy_based_on_old_provider_validation(repository, tmp_path):
    store = LlmProviderConfigStore(tmp_path / "unused", repository=repository)
    await store.initialize()
    snapshot = (await repository.load())[0]
    await store.save_provider(LlmProviderConfig(provider_id="new"))
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        await repository.save_ai_policy(LlmAiPolicy(version=2), expected_version=1,
                                        expected_registry_version=snapshot["registryVersion"])


@pytest.mark.asyncio
async def test_deletion_disables_failover_in_same_registry_write(repository, tmp_path):
    store = LlmProviderConfigStore(tmp_path / "unused", repository=repository)
    await store.initialize()
    await store.save_provider(LlmProviderConfig(provider_id="second"))
    await store.save_failover_policy(LlmFailoverPolicy(enabled=True))
    version = store.registry_version
    await store.delete_provider("second")
    assert store.registry_version == version + 1
    assert not store.get_failover_policy().enabled
    document = (await repository.load())[0]
    assert len(document["providers"]) == 1
    assert document["failoverPolicy"]["enabled"] is False


@pytest.mark.asyncio
async def test_late_initializer_keeps_existing_configuration(repository):
    first = await repository.create_if_missing({"providers": [{"providerId": "winner"}]})
    await repository.save_registry({**first[0], "activeProviderId": "winner"},
                                   expected_version=0, expected_policy_version=1)
    late = await repository.create_if_missing({"providers": [{"providerId": "default"}]})
    assert late[0]["providers"] == [{"providerId": "winner"}]
    assert late[0]["registryVersion"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['empty', 'duplicate', 'blank', 'active_missing'])
async def test_registry_cannot_silently_recreate_or_drop_providers(repository, tmp_path, invalid):
    store = LlmProviderConfigStore(tmp_path / 'unused', repository=repository)
    await store.initialize()
    original = store.list_providers()
    providers = [] if invalid == 'empty' else original * 2 if invalid == 'duplicate' else [replace(original[0], provider_id='')] if invalid == 'blank' else original
    with pytest.raises(ValueError, match='AI_PROVIDER_'):
        await store.save_provider_registry(providers, active_provider_id='missing' if invalid == 'active_missing' else None)
    assert store.registry_version == 0 and store.list_providers() == original


@pytest.mark.asyncio
async def test_referenced_provider_cannot_change_capability_group(repository, tmp_path):
    store = LlmProviderConfigStore(tmp_path / "unused", repository=repository)
    await store.initialize()
    provider = store.list_providers()[0]
    policy = LlmAiPolicy(scenes=(LlmScenePolicy("test", "Test", (
        LlmStagePolicy("invoke", "Test", ("test",), "L2",
                       preferred_provider_id=provider.provider_id),)),))
    await store.save_ai_policy(policy, expected_version=1)
    version = store.registry_version
    with pytest.raises(ValueError, match="AI_PROVIDER_REFERENCED"):
        await store.save_provider(replace(provider, capability_group="vision"))
    assert store.registry_version == version
    assert store.list_providers()[0].capability_group == "text"
    assert (await repository.load())[0]["providers"][0]["capabilityGroup"] == "text"
    cleared = replace(store.get_ai_policy(), scenes=(replace(policy.scenes[0], stages=(
        replace(policy.scenes[0].stages[0], preferred_provider_id=None),)),))
    await store.save_ai_policy(cleared, expected_version=2)
    await store.save_provider(replace(provider, capability_group="vision"))
    assert store.list_providers()[0].capability_group == "vision"


@pytest.mark.asyncio
async def test_health_disable_persists_across_stores_and_preserves_policy(repository, tmp_path):
    first = LlmProviderConfigStore(tmp_path / 'first', repository=repository)
    await first.initialize()
    await first.save_provider(LlmProviderConfig(provider_id='only-free', level='L1', url='https://fixture'))
    await first.save_failover_policy(LlmFailoverPolicy(enabled=True))
    await first.save_ai_policy(LlmAiPolicy(version=1, free_members_l1_only=True), expected_version=1)
    failed = next(p for p in first.list_providers() if p.provider_id == 'only-free')
    policy = first.get_ai_policy()
    assert await first.disable_failed_provider(failed)
    second = LlmProviderConfigStore(tmp_path / 'second', repository=repository)
    await second.initialize()
    disabled = next(p for p in second.list_providers() if p.provider_id == 'only-free')
    assert not disabled.enabled
    assert disabled.health_disabled_reason == 'transient_upstream_failure'
    assert disabled.health_disabled_at
    assert second.get_failover_policy().enabled
    assert second.get_ai_policy() == policy
    assert not await second.disable_failed_provider(failed)  # one incident winner


@pytest.mark.asyncio
async def test_health_disable_does_not_disable_reconfigured_credentials(repository, tmp_path):
    first = LlmProviderConfigStore(tmp_path / 'first', repository=repository)
    await first.initialize()
    failed = first.get_config()
    admin = LlmProviderConfigStore(tmp_path / 'admin', repository=repository)
    await admin.initialize()
    await admin.save_provider(replace(failed, token='fixture-new-credential'))
    assert not await first.disable_failed_provider(failed)
    await admin.refresh()
    assert admin.get_config().enabled
    assert admin.get_config().token == 'fixture-new-credential'


@pytest.mark.asyncio
async def test_health_disable_retries_cas_without_losing_concurrent_other_provider_edit(repository, tmp_path):
    store = LlmProviderConfigStore(tmp_path / 'first', repository=repository)
    await store.initialize()
    await store.save_provider(LlmProviderConfig(provider_id='other', name='Before'))
    failed = store.get_config()
    admin = LlmProviderConfigStore(tmp_path / 'admin', repository=repository)
    await admin.initialize()
    original = repository.save_registry
    raced = False
    async def racing_save(payload, **kwargs):
        nonlocal raced
        if not raced:
            raced = True
            other = next(p for p in admin.list_providers() if p.provider_id == 'other')
            await admin.save_provider(replace(other, name='Concurrent winner'))
        return await original(payload, **kwargs)
    repository.save_registry = racing_save
    assert await store.disable_failed_provider(failed)
    assert next(p for p in store.list_providers() if p.provider_id == 'other').name == 'Concurrent winner'
    assert not store.get_config().enabled
