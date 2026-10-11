"""Explicit late binding to the incoming frozen source manifest, never 'latest'."""
from collections.abc import Mapping, Sequence
from copy import deepcopy
import json

from .regime_runtime import REGIME_DATA_CONFIG_SCHEMA, RegimeRuntimeError, normalize_regime_data_config
from .regime_market_data import REGIME_SOURCE_SCHEMA_VERSION

SOURCE_BINDING_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["binding", "snapshotMode", "session"],
    "properties": {"binding": {"const": "source_manifest.v1"}, "snapshotMode": {"const": "retrospective"}, "session": {"const": "RTH"}},
    "description": "Explicitly bind this computation to the exact frozen incoming studio_regime_source.v1 identity. Resolved identity/hash is retained in evidence; no source fetch or latest-version fallback.",
}
REGIME_DATA_CONFIG_INPUT_SCHEMA = {"oneOf": [REGIME_DATA_CONFIG_SCHEMA, SOURCE_BINDING_SCHEMA]}


def validate_regime_data_input(config):
    if not isinstance(config, Mapping) or "binding" not in config:
        return normalize_regime_data_config(config)
    expected = {"binding": "source_manifest.v1", "snapshotMode": "retrospective", "session": "RTH"}
    if set(config) != set(expected):
        raise RegimeRuntimeError("Binding requires exactly binding, snapshotMode, session.", code="source_binding_invalid", path="dataConfig")
    for key, value in expected.items():
        if type(config[key]) is not str or config[key] != value:
            raise RegimeRuntimeError("Unsupported source binding value.", code="source_binding_invalid", path="dataConfig." + key)
    return dict(expected)


def resolve_regime_data_input(config, rows: Sequence[Mapping]):
    requested = validate_regime_data_input(config)
    if "binding" not in requested:
        return requested
    resolved = None
    for index, row in enumerate(rows):
        source = row.get("regimeSource")
        if not isinstance(source, Mapping) or source.get("schemaVersion") != REGIME_SOURCE_SCHEMA_VERSION or not isinstance(source.get("dataConfig"), Mapping):
            raise RegimeRuntimeError("Incoming frame lacks a resolved frozen source identity.", code="source_binding_unavailable", path=f"rows[{index}].regimeSource")
        identity = normalize_regime_data_config(source["dataConfig"])
        if any(identity[key] != requested[key] for key in ("snapshotMode", "session")):
            raise RegimeRuntimeError("Incoming source does not match the explicit binding mode/session.", code="source_binding_mismatch", path=f"rows[{index}].regimeSource.dataConfig")
        if resolved is None:
            resolved = identity
        elif json.dumps(identity, sort_keys=True) != json.dumps(resolved, sort_keys=True):
            raise RegimeRuntimeError("A bound frame cannot mix frozen source identities.", code="source_binding_mismatch", path=f"rows[{index}].regimeSource.dataConfig")
    if resolved is None:
        raise RegimeRuntimeError("Cannot bind an empty frame.", code="source_binding_unavailable", path="rows")
    return deepcopy(resolved)
