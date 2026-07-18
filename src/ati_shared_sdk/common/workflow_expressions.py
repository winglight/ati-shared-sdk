"""Normalization helpers for persisted Strategy Studio workflow expressions."""

from __future__ import annotations

from typing import Any


def normalize_derived_feature_expression(expression: str) -> str:
    """Convert portable boolean tokens outside quoted string literals."""
    normalized: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(expression):
        character = expression[index]
        if quote is not None:
            normalized.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            normalized.append(character)
        elif expression.startswith("&&", index):
            while normalized and normalized[-1].isspace():
                normalized.pop()
            normalized.append(" and ")
            index += 2
            while index < len(expression) and expression[index].isspace():
                index += 1
            continue
        elif expression.startswith("||", index):
            while normalized and normalized[-1].isspace():
                normalized.pop()
            normalized.append(" or ")
            index += 2
            while index < len(expression) and expression[index].isspace():
                index += 1
            continue
        else:
            normalized.append(character)
        index += 1
    return "".join(normalized)


def normalize_workflow_derived_feature_expressions(workflow: dict[str, Any]) -> None:
    """Normalize derived-feature expressions before validation and persistence."""
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return
    for node in nodes:
        if not isinstance(node, dict):
            continue
        config = node.get("config")
        if not isinstance(config, dict):
            continue
        derived_features = config.get("derivedFeatures")
        if not isinstance(derived_features, dict):
            continue
        for feature_name, expression in derived_features.items():
            if isinstance(expression, str):
                derived_features[feature_name] = normalize_derived_feature_expression(expression)
