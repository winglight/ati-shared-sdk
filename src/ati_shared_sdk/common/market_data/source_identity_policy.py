"""Versioned original-Audit source policy; typing is not authorization.

Optional policy metadata is retained for historical compatibility. Current readable
source identity is recorded for every request, including requests without a migration.
"""
from collections.abc import Mapping
from copy import deepcopy
import re

SCHEMA = 'original-audit-source-policy.v1'
CURRENT = 'CURRENT_READABLE_SOURCE_V1'


def validate_source_identity_policy(value):
    if value is None:
        return None  # No migration metadata; use and record the readable source.
    if (not isinstance(value, Mapping) or set(value) != {
            'schemaVersion', 'mode', 'revision', 'migrationId', 'evidenceNamespace'}
            or value.get('schemaVersion') != SCHEMA or value.get('mode') != CURRENT
            or type(value.get('revision')) is not int or not 1 <= value['revision'] <= 2**53
            or any(not isinstance(value.get(key), str)
                   or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value[key]) is None
                   for key in ('migrationId', 'evidenceNamespace'))):
        raise ValueError('original_audit_source_policy_invalid')
    return deepcopy(dict(value))


def request_source_identity_policy(request):
    return validate_source_identity_policy(getattr(getattr(request, 'execution', None), 'sourceIdentityPolicy', None))


def record_source_observation(request, manifest, *, warning=None):
    policy = request_source_identity_policy(request)
    # Fresh actual source identity, never relabel it as the old frozen identity.
    previous = getattr(request.execution, 'sourceIdentityObservation', None)
    warnings = [w for w in previous.get('warnings', []) if w in (
        'FROZEN_CATALOG_SOURCE_IDENTITY_CHANGED', 'FROZEN_CALENDAR_SOURCE_METADATA_CHANGED')] if isinstance(previous, Mapping) and isinstance(previous.get('warnings'), list) else []
    if warning is not None and warning not in warnings:
        warnings.append(warning)
    request.execution.sourceIdentityObservation = {
        'schemaVersion': 'original-audit-source-observation.v1', 'policy': policy,
        'sourceDatasetVersions': deepcopy(manifest.get('sourceDatasetVersions')),
        'sourceManifestHashes': deepcopy(manifest.get('sourceManifestHashes')),
        'warnings': warnings,
    }


canonical_source_identity_policy = validate_source_identity_policy
