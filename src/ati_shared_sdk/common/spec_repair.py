"""Explicit, reviewable edits for persisted Strategy SPEC documents."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

MAIN_PROTECTION_SEMANTICS = frozenset(
    {"protection.staged", "trailing_stop.atr", "profit_giveback.percent"}
)


def disable_parallel_main_protection(
    document: Mapping[str, Any], *, keep: str
) -> tuple[dict[str, Any], list[str]]:
    """Disable competing rules only when the operator names the one to keep."""

    if keep not in MAIN_PROTECTION_SEMANTICS:
        raise ValueError(f"Unsupported main protection semantic: {keep}")
    result = copy.deepcopy(dict(document))
    runtime = result.get("runtimeSpecs")
    lifecycle = runtime.get("eeSpec") if isinstance(runtime, dict) else None
    if not isinstance(lifecycle, dict):
        return result, []
    rules = lifecycle.get("rules")
    if not isinstance(rules, list):
        return result, []
    enabled = [
        row for row in rules
        if isinstance(row, dict)
        and row.get("enabled", True) is True
        and row.get("semantic") in MAIN_PROTECTION_SEMANTICS
    ]
    if len(enabled) <= 1 or not any(row.get("semantic") == keep for row in enabled):
        return result, []
    changes: list[str] = []
    for row in enabled:
        if row.get("semantic") != keep:
            row["enabled"] = False
            changes.append(f"disabled {row.get('ruleId') or row.get('semantic')} ({row['semantic']})")
    return result, changes


def apply_json_pointer_edits(
    document: Mapping[str, Any], edits: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    """Apply explicit JSON Pointer add/replace/remove edits to one document."""

    result = copy.deepcopy(dict(document))
    changes: list[str] = []
    for edit in edits:
        operation = edit.get("op")
        pointer = edit.get("path")
        if operation not in {"add", "replace", "remove"} or not isinstance(pointer, str):
            raise ValueError("Each edit needs op=add|replace|remove and a JSON Pointer path")
        if not pointer.startswith("/"):
            raise ValueError(f"JSON Pointer must start with '/': {pointer}")
        segments = [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]
        current: Any = result
        for segment in segments[:-1]:
            current = current[int(segment)] if isinstance(current, list) else current[segment]
        key = segments[-1]
        if isinstance(current, list):
            index = len(current) if key == "-" and operation == "add" else int(key)
            if operation == "add":
                current.insert(index, copy.deepcopy(edit.get("value")))
            elif operation == "replace":
                current[index] = copy.deepcopy(edit.get("value"))
            else:
                current.pop(index)
        elif isinstance(current, dict):
            if operation == "remove":
                del current[key]
            elif operation == "replace":
                if key not in current:
                    raise KeyError(pointer)
                current[key] = copy.deepcopy(edit.get("value"))
            else:
                current[key] = copy.deepcopy(edit.get("value"))
        else:
            raise ValueError(f"JSON Pointer parent is not an object or list: {pointer}")
        changes.append(f"{operation} {pointer}")
    return result, changes
