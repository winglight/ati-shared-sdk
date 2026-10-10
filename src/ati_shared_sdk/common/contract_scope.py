"""Validate and fingerprint the authoritative Core Graph contract projection."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any


class ContractScopeBindingMismatch(ValueError):
    """Bounded contract identities only; no source text or provider secrets."""

    def __init__(self, *, expected: set[str], proposed: set[str]) -> None:
        self.diagnostics = {
            "code": "CONTRACT_SCOPE_BINDING_MISMATCH",
            "expectedNodeIds": sorted(expected),
            "proposedNodeIds": sorted(proposed),
            "missingNodeIds": sorted(expected - proposed),
        }
        super().__init__("CONTRACT_SCOPE_BINDING_MISMATCH: missingFromProposal=" + ",".join(self.diagnostics["missingNodeIds"]))


def canonical_contract_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def contract_registry_version(nodes: Sequence[Mapping[str, Any]]) -> str:
    ordered = sorted(nodes, key=lambda item: str(item.get("nodeType") or ""))
    return hashlib.sha256(canonical_contract_json(ordered)).hexdigest()


def _validate_schema_refs(schema: Any) -> None:
    def walk(value: Any):
        if isinstance(value, Mapping):
            ref = value.get("$ref")
            if ref is not None:
                if not isinstance(ref, str) or not ref.startswith("#/"):
                    raise ValueError(f"CONTRACT_REF_UNRESOLVED: {ref}")
                target = schema
                try:
                    for token in ref[2:].split("/"):
                        token = token.replace("~1", "/").replace("~0", "~")
                        target = target[int(token)] if isinstance(target, list) else target[token]
                except (KeyError, IndexError, TypeError, ValueError) as exc:
                    raise ValueError(f"CONTRACT_REF_UNRESOLVED: {ref}") from exc
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(schema)


def compile_contract_scope(*, context: Mapping[str, Any],
                           node_registry: Sequence[Mapping[str, Any]],
                           proposed_scope: Mapping[str, Any] | None = None,
                           max_bytes: int = 1_048_576) -> dict[str, Any]:
    """The semantic resolver owns selection; a model proposal cannot widen it.

    The caller supplies the existing selected-contract projection. Missing
    dependencies fail explicitly; no full-registry packet is ever returned.
    """
    if max_bytes < 1:
        raise ValueError("CONTRACT_BUDGET_INVALID")
    version = contract_registry_version(node_registry)
    registry = {str(item.get("nodeType") or ""): item for item in node_registry}
    if "" in registry or len(registry) != len(node_registry):
        raise ValueError("CONTRACT_REGISTRY_INVALID")
    nodes = context.get("nodeContracts") or []
    node_ids = [str(item.get("nodeType") or "") for item in nodes]
    required = set(context.get("bindingProjection", {}).get("selectedNodeTypes", []))
    # Both contracts are unconditional parts of a publishable Core Graph.
    required.update({"source.market_bars", "execution.trade_signal_batch"})
    missing = required.difference(node_ids)
    if missing:
        raise ValueError("CONTRACT_SCOPE_MISSING: " + ", ".join(sorted(missing)))
    if len(set(node_ids)) != len(node_ids) or any(item not in registry for item in node_ids):
        raise ValueError("CONTRACT_SCOPE_UNKNOWN_NODE")
    for node in nodes:
        _validate_schema_refs(node.get("configSchema") or {})
    computations = context.get("computationContracts") or {}
    computation_ids = sorted(computations)
    available_computations = {
        str(item.get("name") or "") for node in node_registry
        for item in (node.get("computationCatalog") or {}).get("items", [])
        if isinstance(item, Mapping)}
    if any(isinstance(node.get("derivedFeatureFormulaContract"), Mapping) for node in node_registry):
        available_computations.add("feature_formula")
    if set(computation_ids).difference(available_computations):
        raise ValueError("CONTRACT_SCOPE_UNKNOWN_COMPUTATION")
    scope = {"registryVersion": version, "nodeContractIds": sorted(node_ids),
             "computationContractIds": computation_ids,
             "promptFragmentIds": ["operationContract"],
             "schemaRefIds": [context["schemaVersion"]],
             "conventionFileIds": sorted(key for key in ("strategyProfile", "specializedContracts") if key in context)}
    if proposed_scope is not None:
        if not isinstance(proposed_scope, Mapping):
            raise ValueError("CONTRACT_SCOPE_INVALID")
        if proposed_scope.get("registryVersion") != version:
            raise ValueError("CONTRACT_SCOPE_STALE")
        allowed = {"nodeContractIds": set(registry),
                   "computationContractIds": available_computations,
                   "promptFragmentIds": {"operationContract"},
                   "schemaRefIds": {context["schemaVersion"]},
                   "conventionFileIds": {"strategyProfile", "specializedContracts"}}
        for key, ids in allowed.items():
            refs = proposed_scope.get(key, [])
            if not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in ids for ref in refs):
                raise ValueError(f"CONTRACT_SCOPE_UNKNOWN_REF: {key}")
        if required.difference(proposed_scope.get("nodeContractIds", [])):
            raise ContractScopeBindingMismatch(expected=required, proposed=set(proposed_scope.get("nodeContractIds", [])))
    body = canonical_contract_json(context)
    if len(body) > max_bytes:
        raise ValueError(f"CONTRACT_BUDGET_EXCEEDED: {len(body)} > {max_bytes}")
    return {"schemaVersion": "contract-bundle-manifest.v1", "scope": scope,
            "contentHash": hashlib.sha256(body).hexdigest(), "bytes": len(body),
            "estimatedTokens": (len(body) + 2) // 3,
            "tokenEstimateMethod": "utf8-bytes-divided-by-3; not billing usage"}

