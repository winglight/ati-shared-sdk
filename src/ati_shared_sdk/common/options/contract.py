"""Closed wire schemas, normalization, and independent Pydantic model base."""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
import json
from typing import Any, ClassVar

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, model_validator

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
    canonical_bytes(value)  # Reject floats (including integral floats), unsafe integers, invalid Unicode.
    errors = sorted(validator(name).iter_errors(value), key=lambda error: str(list(error.absolute_path)))
    if errors:
        error = errors[0]
        path = "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in error.absolute_path)
        raise OptionDomainError("SPEC_INVALID", error.message, path)
    return normalize_node(SCHEMA["$defs"][name], value)


def content_hash(name: str, value: dict) -> str:
    """Hash precisely the V9.2 definition fields after schema-directed normalization."""
    payload = validate_wire(name, value)
    if name == "PlanVersion":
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
            value = validate_wire(cls._definition, value)
        return value

    @model_validator(mode="after")
    def _semantics(self):
        if self._definition:
            from .semantics import validate_semantics
            validate_semantics(self._definition, self.model_dump(mode="json", by_alias=True))
        return self
