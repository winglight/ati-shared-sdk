"""Explicit versioned Provider upgrades and restore plans, without enabling routing."""
from __future__ import annotations

import copy
from typing import Any, Mapping

from .policies import LlmAiPolicy
from .service import LlmProviderConfig, LlmProviderRegistry, _is_openai_compatible_provider


def upgrade_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    document = copy.deepcopy(dict(payload))
    version = document.get('registryVersion', 0)
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise ValueError('AI_PROVIDER_STORAGE_VERSION_INVALID')
    raw = document.get('providers')
    if not isinstance(raw, list) or not raw:
        raise ValueError('AI_PROVIDER_REQUIRED')
    providers = []
    ids = set()
    for item in raw:
        if not isinstance(item, Mapping) or not str(item.get('providerId') or '').strip():
            raise ValueError('AI_PROVIDER_ID_INVALID')
        provider = LlmProviderConfig.from_payload(item)
        if provider.provider_id in ids:
            raise ValueError('AI_PROVIDER_ID_INVALID')
        ids.add(provider.provider_id)
        providers.append(provider)
    active = document.get('activeProviderId')
    if active is not None and active not in ids:
        raise ValueError('AI_PROVIDER_ID_INVALID')
    policy = LlmAiPolicy.from_payload(document.get('aiPolicy'))
    by_id = {provider.provider_id: provider for provider in providers}
    for scene in policy.scenes:
        for stage in scene.stages:
            if stage.preferred_provider_id and (stage.preferred_provider_id not in by_id or
                    by_id[stage.preferred_provider_id].capability_group != stage.capability_group):
                raise ValueError('AI_PROVIDER_REFERENCED')
    if (policy.routing_enabled or policy.free_members_l1_only) and not any(
            p.enabled and p.level == 'L1' and p.capability_group == 'text' and p.url and
            (p.token or not _is_openai_compatible_provider(p.provider)) for p in providers):
        raise ValueError('AI_LEVEL_UNAVAILABLE')
    registry = LlmProviderRegistry(tuple(providers), active_provider_id=active, ai_policy=policy).normalized()
    document['providers'] = [{**item, **provider.to_payload()} for item, provider in zip(raw, providers)]
    document['activeProviderId'] = registry.active_provider_id
    document['registryVersion'] = version
    document['aiPolicy'] = policy.to_payload()
    document['providerSchemaVersion'] = 1
    # Existing failover settings and extension fields are retained verbatim.
    return document


def restore_payload(snapshot: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    previous = upgrade_payload(snapshot)
    latest = upgrade_payload(current)
    if previous['aiPolicy'] != latest['aiPolicy']:
        raise ValueError('AI_POLICY_CHANGED_RESTORE_REQUIRES_REVIEW')
    previous['registryVersion'] = latest['registryVersion']
    previous['aiPolicy'] = latest['aiPolicy']
    return previous
