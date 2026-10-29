"""Closed wire schemas, normalization, and independent Pydantic model base."""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
import json
from typing import Any, ClassVar

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import model_serializer, BaseModel, ConfigDict, model_validator

from .canonical import (canonical_bytes, decimal_string, decimal_value, digest,
                        utc_datetime, utc_string)
from .errors import OptionDomainError

SCHEMA = json.loads(files(__package__).joinpath("options-domain.schema.json").read_text())


@lru_cache(maxsize=None)
def validator(name: str) -> Draft202012Validator:
    if name not in SCHEMA["$defs"]:
        raise ValueError(f"Unknown option schema {name}")
    return Draft202012Validator({**SCHEMA, "$ref": f"#/$defs/{name}"}, format_checker=FormatChecker())


def normalize_node(node: dict, value: Any) -> Any:
    if "$ref" in node:
        return normalize_node(SCHEMA["$defs"][node["$ref"].split("/")[-1]], value)
    if "anyOf" in node:
        if value is None:
            return None
        candidates = [part for part in node["anyOf"] if part.get("type") != "null"]
        if len(candidates) == 1:
            return normalize_node(candidates[0], value)
        matching = [part for part in candidates if Draft202012Validator(
            {**SCHEMA, **part}, format_checker=FormatChecker()).is_valid(value)]
        if len(matching) != 1:
            raise OptionDomainError("SPEC_INVALID", "Wire value must match one explicit contract version.")
        return normalize_node(matching[0], value)
    if isinstance(value, dict):
        return {key: normalize_node(node["properties"][key], child) for key, child in value.items()}
    if isinstance(value, list):
        return [normalize_node(node["items"], child) for child in value]
    if node.get("format") == "date-time":
        return utc_string(utc_datetime(value))
    if "[0-9]{1,12}" in node.get("pattern", ""):
        return decimal_string(decimal_value(value))
    return value


def validate_wire(name: str, value: Any) -> dict | list:
    wire = canonical_bytes(value)  # Reject floats, unsafe integers, invalid Unicode even on cache hits.
    if len(wire) <= 65536:
        # Cache only pure schema validation/normalization of exact content.
        # Immutable bytes and a fresh decoded result prevent caller mutations
        # from changing cached evidence. Dynamic semantics/authority are never
        # cached and still run at every service boundary.
        return json.loads(_validated_wire(name, wire))
    return _validate_wire(name, value)


@lru_cache(maxsize=256)
def _validated_wire(name: str, wire: bytes) -> bytes:
    return canonical_bytes(_validate_wire(name, json.loads(wire)))


def _validate_wire(name: str, value: Any) -> dict | list:
    errors = sorted(validator(name).iter_errors(value), key=lambda error: str(list(error.absolute_path)))
    if errors:
        error = errors[0]
        path = "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in error.absolute_path)
        raise OptionDomainError("SPEC_INVALID", error.message, path)
    return normalize_node(SCHEMA["$defs"][name], value)


def content_hash(name: str, value: dict) -> str:
    """Hash precisely the V9.2 definition fields after schema-directed normalization."""
    payload = validate_wire(name, value)
    if name in {"PlanVersion", "LegacyPlanVersion"}:
        payload = payload["spec"]
    else:
        excludes = {
            "CanonicalContract": {"contract_id"},
            "OptionStrategyVersion": {"content_hash", "name", "status", "resource_version"},
            "OptionSelection": {"content_hash", "created_at"},
            "OptionOrderGroupCommand": {"payload_hash"},
            "SelectionBundlePayload": {"payload_hash"},
        }.get(name, {"content_hash"})
        payload = {key: child for key, child in payload.items() if key not in excludes}
    if "legs" in payload:
        payload["legs"] = sorted(payload["legs"], key=lambda leg: leg["leg_id"])
    if name == "SelectionBundlePayload":
        payload["selections"] = sorted(payload["selections"], key=lambda selection: selection["selection_id"])
    return digest(payload)


class OptionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, revalidate_instances="always")
    _definition: ClassVar[str | None] = None

    @model_serializer(mode="wrap")
    def _omit_absent_extensions(self, handler):
        # Optional additions must not change hashes of previously confirmed plans.
        wire = handler(self)
        if self._definition:
            definition = SCHEMA["$defs"][self._definition]
            for key in set(definition["properties"]) - set(definition.get("required", [])):
                if wire.get(key) is None:
                    wire.pop(key, None)
        else:
            # Generated inline objects also gain optional extensions. Required
            # nullable fields remain explicit, just as in named definitions.
            for name, field in type(self).model_fields.items():
                key = field.alias or name
                if not field.is_required() and wire.get(key) is None:
                    wire.pop(key, None)
        return wire

    @model_validator(mode="before")
    @classmethod
    def _wire(cls, value):
        def payload(item):
            if isinstance(item, BaseModel):
                return item.model_dump(mode="json", by_alias=True)
            if isinstance(item, dict):
                return {key: payload(child) for key, child in item.items()}
            if isinstance(item, list):
                return [payload(child) for child in item]
            return item

        value = payload(value)
        if cls._definition:
            # Pydantic revalidation of an existing frozen model exposes optional
            # defaults as None before serializers run. Treat absent extensions
            # consistently at every nesting level, preserving required nulls.
            def omit_extensions(node, item):
                if '$ref' in node:
                    return omit_extensions(SCHEMA['$defs'][node['$ref'].split('/')[-1]], item)
                if isinstance(item, dict) and 'properties' in node:
                    required = set(node.get('required', []))
                    return {key: omit_extensions(node['properties'].get(key, {}), child)
                            for key, child in item.items()
                            if child is not None or key in required or key not in node['properties']}
                if isinstance(item, list):
                    return [omit_extensions(node.get('items', {}), child) for child in item]
                return item
            value = validate_wire(cls._definition, omit_extensions(SCHEMA['$defs'][cls._definition], value))
        return value

    @model_validator(mode="after")
    def _semantics(self):
        if self._definition:
            from .semantics import validate_semantics
            validate_semantics(self._definition, self.model_dump(mode="json", by_alias=True))
        return self
