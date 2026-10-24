"""Versioned, deterministic adapters into the canonical computation contract."""

from __future__ import annotations

import ast
from copy import deepcopy
import re
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY

from .computation_contracts import (
    FORMULA_IMPLEMENTATION_NAME,
    FORMULA_IMPLEMENTATION_VERSION,
    FORMULA_LANGUAGE_VERSION,
    COMPUTATION_TRANSFORM_V1,
    INDICATOR_PACK_V2,
    INDICATOR_PACK_V3,
    ComputationConfigError,
)


_RAW_REFS = frozenset({"symbol", "timestamp", "time", "timeframe", "barIndex", "open", "high", "low", "close", "volume", "hlc3", "ohlc4", "frame"})


def canonicalize_indicator_pack_config(config: Mapping[str, Any]) -> dict[str, Any]:
    version = str(config.get("version") or INDICATOR_PACK_V2).strip()
    if version in {INDICATOR_PACK_V3, COMPUTATION_TRANSFORM_V1}:
        result = deepcopy(dict(config))
        result.pop('preserveSourceAvailability', None)
        result.update(_source_clock_contract(config))
        return result
    if version != INDICATOR_PACK_V2:
        raise ComputationConfigError("computation_config_invalid", f"Unsupported indicator pack version `{version}`.", path="version")
    return _adapt_v2(config)


_V3_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_FORMULA_RAW_NAMES = frozenset({
    "symbol", "timestamp", "time", "timeframe", "barIndex", "open", "high",
    "low", "close", "volume", "hlc3", "ohlc4", "frame",
})


class _V3FormulaNamespaceTransformer(ast.NodeTransformer):
    def __init__(self, feature_aliases: set[str]) -> None:
        self.feature_aliases = feature_aliases
        self.inputs: set[str] = set()

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if not isinstance(node.ctx, ast.Load):
            return node
        if node.id in self.feature_aliases:
            self.inputs.add(node.id)
            return ast.copy_location(
                ast.Attribute(value=ast.Name(id="input", ctx=ast.Load()), attr=node.id, ctx=ast.Load()),
                node,
            )
        if node.id in _FORMULA_RAW_NAMES:
            return ast.copy_location(
                ast.Attribute(value=ast.Name(id="bar", ctx=ast.Load()), attr=node.id, ctx=ast.Load()),
                node,
            )
        return node


def migrate_indicator_pack_v2_to_v3(config: Mapping[str, Any]) -> dict[str, Any]:
    """Materialize a reviewable V3 config; never mutate or persist the V2 input."""
    from .computation_compiler import ComputationCompiler

    version = str(config.get("version") or INDICATOR_PACK_V2).strip()
    if version == INDICATOR_PACK_V3:
        migrated = deepcopy(dict(config))
        ComputationCompiler().compile(migrated)
        return migrated
    if version != INDICATOR_PACK_V2:
        raise ComputationConfigError(
            "indicator_pack_version_invalid",
            f"Only {INDICATOR_PACK_V2} can be migrated to {INDICATOR_PACK_V3}.",
            path="version",
        )

    plan = ComputationCompiler().compile(config)
    all_aliases = set(plan.output_aliases)
    used_ids: set[str] = set()
    computations: list[dict[str, Any]] = []
    for position, compiled in enumerate(plan.computations, start=1):
        computation_id = compiled.computation_id.lstrip("_") or f"computation_{position}"
        computation_id = re.sub(r"[^a-z0-9_]+", "_", computation_id.lower())
        if not _V3_ID_RE.fullmatch(computation_id):
            computation_id = f"computation_{position}"
        base_id = computation_id
        suffix = 2
        while computation_id in used_ids:
            computation_id = f"{base_id}_{suffix}"
            suffix += 1
        used_ids.add(computation_id)

        inputs = {
            name: (
                {"type": "seriesList", "refs": list(reference.refs)}
                if reference.value_type == "seriesList"
                else {"type": "series", "ref": reference.refs[0]}
            )
            for name, reference in compiled.inputs.items()
        }
        parameters = {
            key: deepcopy(value)
            for key, value in compiled.parameters.items()
            if key != "legacyFormula"
        }
        if compiled.kind == "formula":
            expression = str(parameters.get("expression") or "").strip()
            tree = ast.parse(expression, mode="eval")
            transformer = _V3FormulaNamespaceTransformer(all_aliases - set(compiled.outputs.values()))
            tree = ast.fix_missing_locations(transformer.visit(tree))
            parameters["expression"] = ast.unparse(tree)
            for name in sorted(transformer.inputs):
                inputs[name] = {"type": "series", "ref": f"feature.{name}"}

        condition: dict[str, Any] = {"type": compiled.condition.condition_type}
        if compiled.condition.condition_type == "expression":
            condition.update({
                "language": FORMULA_LANGUAGE_VERSION,
                "expression": compiled.condition.expression,
                "onFalse": "null",
                "onNull": compiled.condition.on_null,
            })
        computations.append({
            "id": computation_id,
            "kind": compiled.kind,
            "implementation": {
                "name": compiled.implementation_name,
                "version": compiled.implementation_version,
            },
            "inputs": inputs,
            "parameters": parameters,
            "condition": condition,
            "outputs": dict(compiled.outputs),
        })

    migrated = {"version": INDICATOR_PACK_V3, "computations": computations, **_source_clock_contract(config)}
    ComputationCompiler().compile(migrated)
    return migrated


def _adapt_v2(config: Mapping[str, Any]) -> dict[str, Any]:
    computations: list[dict[str, Any]] = []
    configured = config.get("features")
    configured_features = list(configured) if isinstance(configured, Sequence) and not isinstance(configured, (str, bytes)) else []
    configured_aliases = {
        str(alias).strip()
        for item in configured_features
        if isinstance(item, Mapping)
        for alias in (item.get("outputs") if isinstance(item.get("outputs"), Sequence) and not isinstance(item.get("outputs"), (str, bytes)) else [])
        if isinstance(alias, str) and alias.strip()
    }

    legacy = (
        ("__legacy_hma", "hma", {"length": int(config.get("hmaLen") or 30)}, {"value": "hma"}),
        ("__legacy_rsi", "rsi", {"length": int(config.get("rsiLen") or 14)}, {"value": "rsi"}),
        ("__legacy_atr", "atr", {"length": 14}, {"value": "atr"}),
        (
            "__legacy_dmi",
            "dmi",
            {"length": int(config.get("adxLen") or 14), "smoothing": int(config.get("adxSmooth") or 14)},
            {"plusDi": "plusDi", "minusDi": "minusDi", "adx": "adx"},
        ),
    )
    # Declarative v2 configs run only their saved features/formulas. The old
    # node-wide HMA/RSI/ATR/DMI bundle is retained only when its legacy length
    # fields are actually present (schema normalization may add version=v2).
    include_legacy_bundle = (
        any(key in config for key in ("hmaLen", "rsiLen", "adxLen", "adxSmooth"))
        or (not configured_features and "derivedFeatures" not in config)
    )
    if include_legacy_bundle:
        for computation_id, name, parameters, outputs in legacy:
            if set(outputs.values()) & configured_aliases:
                continue
            kernel = INDICATOR_REGISTRY.resolve(name, "1.0.0")
            computations.append(_indicator_instance(computation_id, kernel.definition.name, parameters, outputs, {}))

    for index, raw_item in enumerate(configured_features):
        if not isinstance(raw_item, Mapping):
            raise ComputationConfigError("indicator_pack_v2_migration_failed", "Every v2 feature must be an object.", path=f"features[{index}]")
        unknown_fields = sorted(set(raw_item) - {"id", "type", "inputs", "params", "outputs"})
        if unknown_fields:
            raise ComputationConfigError(
                "indicator_pack_feature_fields_retired",
                f"v2 feature contains unsupported fields: {', '.join(unknown_fields)}.",
                path=f"features[{index}]",
            )
        raw_name = str(raw_item.get("type") or "").strip()
        name = raw_name.lower()
        if raw_name != name:
            raise ComputationConfigError(
                "indicator_pack_feature_type_noncanonical",
                f"v2 feature type must use lowercase registry name `{name}`.",
                path=f"features[{index}].type",
            )
        try:
            kernel = INDICATOR_REGISTRY.resolve(name, "1.0.0")
        except ValueError as exc:
            raise ComputationConfigError("indicator_pack_v2_migration_failed", str(exc), path=f"features[{index}].type") from exc
        raw_outputs = raw_item.get("outputs")
        aliases = [str(item).strip() for item in raw_outputs] if isinstance(raw_outputs, Sequence) and not isinstance(raw_outputs, (str, bytes)) else []
        ports = [item.name for item in kernel.definition.output_ports]
        if not aliases or len(aliases) > len(ports):
            raise ComputationConfigError("indicator_pack_v2_migration_failed", f"{name} outputs do not match its registered ports.", path=f"features[{index}].outputs")
        outputs = {port: alias for port, alias in zip(ports, aliases, strict=False)}
        raw_inputs = raw_item.get("inputs") if isinstance(raw_item.get("inputs"), Mapping) else {}
        if name == "lorentzian_classification" and not raw_inputs.get("featureRefs"):
            raise ComputationConfigError(
                "lorentzian_feature_refs_required",
                "lorentzian_classification requires at least one featureRefs entry.",
                path=f"features[{index}].inputs.featureRefs",
            )
        inputs: dict[str, Any] = {}
        for port in kernel.definition.input_ports:
            if port.multiple:
                values = raw_inputs.get("featureRefs")
                if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                    inputs[port.name] = {"type": "seriesList", "refs": [_normalize_ref(value) for value in values]}
            elif port.name == "source" and raw_inputs.get("source") is not None:
                inputs[port.name] = {"type": "series", "ref": _normalize_ref(raw_inputs.get("source"))}
        parameters = dict(raw_item.get("params")) if isinstance(raw_item.get("params"), Mapping) else {}
        computation_id = str(raw_item.get("id") or f"{name}_{index + 1}").strip()
        computations.append(_indicator_instance(computation_id, name, parameters, outputs, inputs))

    derived = config.get("derivedFeatures")
    if isinstance(derived, Mapping):
        for name, expression in derived.items():
            alias = str(name).strip()
            if not alias or not str(expression).strip():
                continue
            computations.append(
                {
                    "id": f"formula_{alias}",
                    "kind": "formula",
                    "implementation": {"name": FORMULA_IMPLEMENTATION_NAME, "version": FORMULA_IMPLEMENTATION_VERSION},
                    "inputs": {},
                    "parameters": {"expression": str(expression).strip(), "language": FORMULA_LANGUAGE_VERSION},
                    "condition": {"type": "always"},
                    "outputs": {"value": alias},
                    "legacyFormula": True,
                }
            )
    return {"version": INDICATOR_PACK_V3, "sourceVersion": INDICATOR_PACK_V2, "computations": computations,
            **_source_clock_contract(config)}


def _indicator_instance(
    computation_id: str,
    name: str,
    parameters: Mapping[str, Any],
    outputs: Mapping[str, str],
    inputs: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "id": computation_id,
        "kind": "indicator",
        "implementation": {"name": name, "version": "1.0.0"},
        "inputs": dict(inputs),
        "parameters": dict(parameters),
        "condition": {"type": "always"},
        "outputs": dict(outputs),
        "legacyAdapter": True,
    }


def _normalize_ref(value: Any) -> str:
    ref = str(value or "").strip()
    if ref.startswith(("bar.", "feature.")):
        return ref
    return f"bar.{ref}" if ref in _RAW_REFS else f"feature.{ref}"


__all__ = ["canonicalize_indicator_pack_config", "migrate_indicator_pack_v2_to_v3"]


def _source_clock_contract(config):
    value = config.get('preserveSourceAvailability', False)
    if type(value) is not bool:
        raise ComputationConfigError('computation_config_invalid',
            'preserveSourceAvailability must be an explicit boolean.', path='preserveSourceAvailability')
    return {'preserveSourceAvailability': True} if value else {}
