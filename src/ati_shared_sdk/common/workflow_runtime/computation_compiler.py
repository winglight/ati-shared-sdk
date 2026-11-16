"""Compile indicator/formula configuration into one immutable execution plan."""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
import hashlib
import json
import re
from typing import Any

from ati_shared_sdk.common.history_requirements import EMPTY_HISTORY_REQUIREMENT, HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY, IndicatorRegistry
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import validate_and_materialize_parameters

from .computation_contracts import (
    ANNOTATED_SERIES_REFERENCE_TYPES,
    FORMULA_IMPLEMENTATION_NAME,
    FORMULA_IMPLEMENTATION_VERSION,
    FORMULA_LANGUAGE_VERSION,
    INDICATOR_PACK_V2,
    CompiledComputation,
    CompiledComputationPlan,
    CompiledCondition,
    ComputationConfigError,
    TypedReference,
)
from .computation_migrations import canonicalize_indicator_pack_config
from .formula_feature_engine import (
    FormulaFeatureCompilationError,
    analyze_formula_feature,
    formula_feature_field_type,
)


_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# Existing Strategy Studio feature names use both lower-camel and snake_case.
# Keep that persisted compatibility at the compiler boundary while still
# rejecting paths, whitespace, punctuation, and reserved raw-bar names.
_ALIAS_RE = re.compile(r"^[a-z][A-Za-z0-9_]*$")
_RAW_REF_NAMES = frozenset({"symbol", "timestamp", "time", "timeframe", "barIndex", "open", "high", "low", "close", "volume", "hlc3", "ohlc4", "frame"})
_COMPUTATION_FIELDS = frozenset({"id", "kind", "implementation", "inputs", "parameters", "condition", "outputs"})


class _InputNamespaceTransformer(ast.NodeTransformer):
    def __init__(self, names: set[str]) -> None:
        self.names = names

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if isinstance(node.value, ast.Name) and node.value.id == "input":
            if node.attr not in self.names:
                raise ValueError(f"Unknown formula input `{node.attr}`.")
            return ast.copy_location(ast.Name(id=f"__input_{node.attr}", ctx=ast.Load()), node)
        return self.generic_visit(node)


class ComputationCompiler:
    def __init__(self, *, indicator_registry: IndicatorRegistry = INDICATOR_REGISTRY) -> None:
        self._indicator_registry = indicator_registry
        self._kind_compilers: dict[str, Callable[..., CompiledComputation]] = {
            "indicator": self._compile_indicator,
            "formula": self._compile_formula,
        }

    def compile(self, config: Mapping[str, Any]) -> CompiledComputationPlan:
        canonical = canonicalize_indicator_pack_config(config)
        source_version = str(canonical.get("sourceVersion") or canonical.get("version") or "")
        allowed_pack_fields = {"version", "computations", "preserveSourceAvailability"}
        if source_version == INDICATOR_PACK_V2:
            allowed_pack_fields.add("sourceVersion")
        unknown_pack_fields = sorted(set(canonical) - allowed_pack_fields)
        if unknown_pack_fields:
            raise ComputationConfigError(
                "computation_config_invalid",
                f"Unknown indicator pack fields: {', '.join(unknown_pack_fields)}.",
                path=unknown_pack_fields[0],
            )
        raw_computations = canonical.get("computations")
        if not isinstance(raw_computations, Sequence) or isinstance(raw_computations, (str, bytes)):
            raise ComputationConfigError("computation_config_invalid", "computations must be an array.", path="computations")

        raw_items: list[Mapping[str, Any]] = []
        ids: set[str] = set()
        alias_producers: dict[str, str] = {}
        for index, raw in enumerate(raw_computations):
            if not isinstance(raw, Mapping):
                raise ComputationConfigError("computation_config_invalid", "Every computation must be an object.", path=f"computations[{index}]")
            computation_id = str(raw.get("id") or "").strip()
            if not computation_id:
                raise ComputationConfigError("computation_config_invalid", "Computation id is required.", path=f"computations[{index}].id")
            if source_version != INDICATOR_PACK_V2 and not _ID_RE.fullmatch(computation_id):
                raise ComputationConfigError("computation_config_invalid", f"Invalid computation id `{computation_id}`.", path=f"computations[{index}].id", computation_id=computation_id)
            if computation_id in ids:
                raise ComputationConfigError("computation_config_invalid", f"Duplicate computation id `{computation_id}`.", path=f"computations[{index}].id", computation_id=computation_id)
            ids.add(computation_id)
            allowed_fields = set(_COMPUTATION_FIELDS)
            if source_version == INDICATOR_PACK_V2:
                allowed_fields.update({"legacyAdapter", "legacyFormula"})
            unknown_fields = sorted(set(raw) - allowed_fields)
            if unknown_fields:
                raise ComputationConfigError(
                    "computation_config_invalid",
                    f"Unknown computation fields: {', '.join(unknown_fields)}.",
                    path=f"computations[{index}].{unknown_fields[0]}",
                    computation_id=computation_id,
                )
            for field in ("implementation", "inputs", "parameters", "condition"):
                if not isinstance(raw.get(field), Mapping):
                    raise ComputationConfigError(
                        "computation_config_invalid",
                        f"{field} must be an object.",
                        path=f"computations[{index}].{field}",
                        computation_id=computation_id,
                    )
            outputs = raw.get("outputs")
            if not isinstance(outputs, Mapping) or not outputs:
                raise ComputationConfigError("computation_output_port_invalid", "outputs must be a non-empty port mapping.", path=f"computations[{index}].outputs", computation_id=computation_id)
            for port, raw_alias in outputs.items():
                alias = str(raw_alias).strip()
                if not _ALIAS_RE.fullmatch(alias):
                    raise ComputationConfigError("computation_output_port_invalid", f"Invalid output alias `{alias}`.", path=f"computations[{index}].outputs.{port}", computation_id=computation_id)
                if alias in _RAW_REF_NAMES:
                    raise ComputationConfigError("feature_kernel_output_conflict", f"Output alias `{alias}` is reserved.", path=f"computations[{index}].outputs.{port}", computation_id=computation_id)
                if alias in alias_producers:
                    raise ComputationConfigError("feature_kernel_output_conflict", f"Output alias `{alias}` is already produced by `{alias_producers[alias]}`.", path=f"computations[{index}].outputs.{port}", computation_id=computation_id)
                alias_producers[alias] = computation_id
            raw_items.append(raw)

        compiled: list[CompiledComputation] = []
        all_aliases = set(alias_producers)
        alias_types = {alias: "number" for alias in all_aliases}
        for raw in raw_items:
            if str(raw.get("kind") or "").strip() != "formula":
                continue
            parameters = raw.get("parameters") if isinstance(raw.get("parameters"), Mapping) else {}
            expression = str(parameters.get("expression") or "").strip()
            try:
                body = ast.parse(expression, mode="eval").body
            except SyntaxError:
                continue
            output_type = (
                "boolean"
                if isinstance(body, (ast.BoolOp, ast.Compare))
                or (isinstance(body, ast.UnaryOp) and isinstance(body.op, ast.Not))
                else "number"
            )
            outputs = raw.get("outputs") if isinstance(raw.get("outputs"), Mapping) else {}
            for alias in outputs.values():
                alias_types[str(alias)] = output_type
        for index, raw in enumerate(raw_items):
            kind = str(raw.get("kind") or "").strip()
            compiler = self._kind_compilers.get(kind)
            if compiler is None:
                raise ComputationConfigError("computation_kind_unknown", f"Unknown computation kind `{kind}`.", path=f"computations[{index}].kind", computation_id=str(raw.get("id") or ""))
            compiled.append(
                compiler(
                    raw,
                    index=index,
                    source_version=source_version,
                    all_aliases=all_aliases,
                    alias_producers=alias_producers,
                    alias_types=alias_types,
                )
            )

        ordered = self._topological_order(compiled, alias_producers)
        cumulative_history: dict[str, HistoryRequirement] = {}
        for item in ordered:
            upstream = EMPTY_HISTORY_REQUIREMENT
            for dependency in item.dependencies:
                upstream = upstream.union(cumulative_history[dependency])
            cumulative_history[item.computation_id] = upstream.then(item.required_history)
        required_history = EMPTY_HISTORY_REQUIREMENT
        for requirement in cumulative_history.values():
            required_history = required_history.union(requirement)
        if self._indicator_registry is INDICATOR_REGISTRY:
            from .feature_config_registry import get_execution_computation_catalog

            catalog_fingerprint = str(get_execution_computation_catalog()["fingerprint"])
        else:
            catalog_fingerprint = hashlib.sha256(
                json.dumps(
                    self._indicator_registry.catalog(),
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ).encode("utf-8")
            ).hexdigest()
        fingerprint_payload = {
            "canonicalConfig": canonical,
            "catalogFingerprint": catalog_fingerprint,
            "formulaLanguageVersion": FORMULA_LANGUAGE_VERSION,
            "requiredHistory": required_history.as_dict(),
            "implementations": [
                [item.implementation_name, item.implementation_version]
                for item in ordered
            ],
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()
        return CompiledComputationPlan(
            source_version=source_version,
            computations=tuple(ordered),
            output_aliases=tuple(alias_producers),
            required_history=required_history,
            canonical_config=deepcopy(canonical),
            fingerprint=fingerprint,
            catalog_fingerprint=catalog_fingerprint,
        )

    def _compile_indicator(self, raw: Mapping[str, Any], *, index: int, source_version: str, all_aliases: set[str], alias_producers: Mapping[str, str], alias_types: Mapping[str, str]) -> CompiledComputation:
        computation_id = str(raw.get("id") or "")
        implementation = raw.get("implementation")
        if not isinstance(implementation, Mapping):
            raise ComputationConfigError("indicator_implementation_unknown", "Indicator implementation is required.", path=f"computations[{index}].implementation", computation_id=computation_id)
        self._reject_unknown_fields(
            implementation,
            {"name", "version"},
            path=f"computations[{index}].implementation",
            computation_id=computation_id,
        )
        name, version = str(implementation.get("name") or "").strip(), str(implementation.get("version") or "").strip()
        try:
            kernel = self._indicator_registry.resolve(name, version)
        except ValueError as exc:
            raise ComputationConfigError("indicator_implementation_unknown", str(exc), path=f"computations[{index}].implementation", computation_id=computation_id) from exc
        supplied_parameters = raw.get("parameters") if isinstance(raw.get("parameters"), Mapping) else {}
        supported_sources = kernel.catalog_metadata().get("supportedSourceVersions")
        if supported_sources and source_version not in supported_sources:
            raise ComputationConfigError("computation_source_version_unsupported", "This kernel requires the typed v3 computation contract with mandatory evidence ports; migrate the configuration first.", path=f"computations[{index}].implementation", computation_id=computation_id)
        for field in kernel.catalog_metadata().get("requiredExplicitParameters", []):
            if field not in supplied_parameters:
                raise ComputationConfigError("computation_parameter_invalid", f"Parameter `{field}` must be explicitly supplied.", path=f"computations[{index}].parameters.{field}", computation_id=computation_id)
        if kernel.catalog_metadata().get("conditionPolicy") == "always" and dict(raw.get("condition") or {}).get("type") != "always":
            raise ComputationConfigError("computation_condition_invalid", "This kernel preserves evidence at every bar and requires an always condition; filter its value downstream.", path=f"computations[{index}].condition", computation_id=computation_id)
        try:
            parameters = validate_and_materialize_parameters(kernel.definition, supplied_parameters, apply_defaults=source_version == INDICATOR_PACK_V2 or bool(raw.get("legacyAdapter")))
        except ValueError as exc:
            raise ComputationConfigError("computation_parameter_invalid", str(exc), path=f"computations[{index}].parameters", computation_id=computation_id) from exc

        inputs = self._compile_inputs(
            raw.get("inputs"),
            kernel.definition.input_ports,
            index=index,
            computation_id=computation_id,
            apply_defaults=source_version == INDICATOR_PACK_V2 or bool(raw.get("legacyAdapter")),
            source_version=source_version,
        )
        try:
            kernel.validate_configuration(inputs, parameters)
        except ValueError as exc:
            detail_path = getattr(exc, "path", "")
            if detail_path and not detail_path.startswith("parameters."):
                detail_path = "parameters." + detail_path
            error_path = f"computations[{index}]" + ("." + detail_path if detail_path else "")
            raise ComputationConfigError("computation_configuration_invalid", str(exc), path=error_path, computation_id=computation_id) from exc
        output_mapping = {str(key): str(value) for key, value in dict(raw.get("outputs") or {}).items()}
        registered_ports = {item.name for item in kernel.definition.output_ports}
        if not set(output_mapping) <= registered_ports or (source_version != INDICATOR_PACK_V2 and set(output_mapping) != registered_ports):
            raise ComputationConfigError("computation_output_port_invalid", f"Outputs for {name} must match registered ports {sorted(registered_ports)}.", path=f"computations[{index}].outputs", computation_id=computation_id)
        dependencies = self._dependencies_for_inputs(inputs, alias_producers, index=index, computation_id=computation_id)
        condition, condition_history = self._compile_condition(raw.get("condition"), inputs, all_aliases, alias_types, index=index, computation_id=computation_id)
        return CompiledComputation(
            computation_id=computation_id,
            kind="indicator",
            implementation_name=name,
            implementation_version=version,
            inputs=inputs,
            parameters=parameters,
            outputs=output_mapping,
            condition=condition,
            dependencies=dependencies,
            required_history=kernel.required_history(parameters).union(
                HistoryRequirement.bars(condition_history)
            ),
            kernel=kernel,
        )

    def _compile_formula(self, raw: Mapping[str, Any], *, index: int, source_version: str, all_aliases: set[str], alias_producers: Mapping[str, str], alias_types: Mapping[str, str]) -> CompiledComputation:
        computation_id = str(raw.get("id") or "")
        implementation = raw.get("implementation")
        name = str(implementation.get("name") or "").strip() if isinstance(implementation, Mapping) else ""
        version = str(implementation.get("version") or "").strip() if isinstance(implementation, Mapping) else ""
        if isinstance(implementation, Mapping):
            self._reject_unknown_fields(
                implementation,
                {"name", "version"},
                path=f"computations[{index}].implementation",
                computation_id=computation_id,
            )
        if (name, version) != (FORMULA_IMPLEMENTATION_NAME, FORMULA_IMPLEMENTATION_VERSION):
            raise ComputationConfigError("formula_language_unknown", f"Unknown formula implementation {name}@{version}.", path=f"computations[{index}].implementation", computation_id=computation_id)
        parameters = raw.get("parameters") if isinstance(raw.get("parameters"), Mapping) else {}
        self._reject_unknown_fields(
            parameters,
            {"expression", "language"},
            path=f"computations[{index}].parameters",
            computation_id=computation_id,
        )
        expression = str(parameters.get("expression") or "").strip()
        language = str(parameters.get("language") or FORMULA_LANGUAGE_VERSION).strip()
        if not expression or language != FORMULA_LANGUAGE_VERSION:
            raise ComputationConfigError("formula_language_unknown", "Formula expression and feature_formula.v2 language are required.", path=f"computations[{index}].parameters", computation_id=computation_id)
        inputs = self._compile_untyped_inputs(
            raw.get("inputs"),
            index=index,
            computation_id=computation_id,
            source_version=source_version,
        )
        dependencies = set(self._dependencies_for_inputs(inputs, alias_producers, index=index, computation_id=computation_id))
        try:
            tree, analysis = self._compile_expression(expression, inputs, all_aliases, alias_types, legacy=bool(raw.get("legacyFormula")), feature_name=computation_id)
        except (ValueError, FormulaFeatureCompilationError) as exc:
            raise ComputationConfigError("formula_parse_invalid", str(exc), path=f"computations[{index}].parameters.expression", computation_id=computation_id) from exc
        if bool(raw.get("legacyFormula")):
            dependencies.update(alias_producers[name] for name in analysis.get("dependencies", []) if name in alias_producers)
        output_mapping = {str(key): str(value) for key, value in dict(raw.get("outputs") or {}).items()}
        if set(output_mapping) != {"value"}:
            raise ComputationConfigError("computation_output_port_invalid", "Formula outputs must map the `value` port.", path=f"computations[{index}].outputs", computation_id=computation_id)
        condition, condition_history = self._compile_condition(raw.get("condition"), inputs, all_aliases, alias_types, index=index, computation_id=computation_id)
        return CompiledComputation(
            computation_id=computation_id,
            kind="formula",
            implementation_name=name,
            implementation_version=version,
            inputs=inputs,
            parameters={"expression": expression, "language": language, "legacyFormula": bool(raw.get("legacyFormula"))},
            outputs=output_mapping,
            condition=condition,
            dependencies=tuple(sorted(dependencies)),
            required_history=HistoryRequirement.bars(
                max(int(analysis.get("minimumWarmupBars") or 0), condition_history)
            ),
            formula_tree=tree,
        )

    def _compile_inputs(
        self,
        raw_inputs: Any,
        definitions: Sequence[Any],
        *,
        index: int,
        computation_id: str,
        apply_defaults: bool,
        source_version: str,
    ) -> dict[str, TypedReference]:
        supplied = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        registered = {item.name: item for item in definitions}
        unknown = sorted(set(supplied) - set(registered))
        if unknown:
            raise ComputationConfigError("computation_input_unknown", f"Unknown input ports: {', '.join(unknown)}.", path=f"computations[{index}].inputs", computation_id=computation_id)
        result: dict[str, TypedReference] = {}
        for name, definition in registered.items():
            value = supplied.get(name)
            if value is None and (apply_defaults or definition.default_ref is not None):
                if definition.multiple:
                    value = {"type": "seriesList", "refs": [definition.default_ref] if definition.default_ref else []}
                else:
                    value = {"type": "series", "ref": definition.default_ref}
            if value is None:
                if definition.required:
                    raise ComputationConfigError("computation_input_unknown", f"Input port `{name}` is required.", path=f"computations[{index}].inputs.{name}", computation_id=computation_id)
                continue
            result[name] = self._parse_reference(
                value,
                path=f"computations[{index}].inputs.{name}",
                computation_id=computation_id,
                source_version=source_version,
            )
            if definition.multiple and result[name].value_type != "seriesList":
                raise ComputationConfigError("computation_input_type_mismatch", f"Input port `{name}` requires seriesList.", path=f"computations[{index}].inputs.{name}", computation_id=computation_id)
            allowed_refs = tuple(definition.allowed_refs)
            if source_version == "computation_transform.v1":
                allowed_refs = tuple(ref.replace("bar.", "source.", 1) for ref in allowed_refs)
            if allowed_refs and any(ref not in allowed_refs for ref in result[name].refs):
                raise ComputationConfigError(
                    "computation_input_unknown",
                    f"Input port `{name}` only accepts: {', '.join(allowed_refs)}.",
                    path=f"computations[{index}].inputs.{name}",
                    computation_id=computation_id,
                )
        return result

    def _compile_untyped_inputs(
        self,
        raw_inputs: Any,
        *,
        index: int,
        computation_id: str,
        source_version: str,
    ) -> dict[str, TypedReference]:
        if not isinstance(raw_inputs, Mapping):
            return {}
        return {
            str(name): self._parse_reference(
                value,
                path=f"computations[{index}].inputs.{name}",
                computation_id=computation_id,
                source_version=source_version,
            )
            for name, value in raw_inputs.items()
        }

    def _parse_reference(
        self,
        value: Any,
        *,
        path: str,
        computation_id: str,
        source_version: str,
    ) -> TypedReference:
        if not isinstance(value, Mapping):
            raise ComputationConfigError("computation_input_type_mismatch", "Input reference must be an object.", path=path, computation_id=computation_id)
        value_type = str(value.get("type") or "").strip()
        if value_type in ANNOTATED_SERIES_REFERENCE_TYPES:
            value_type = "series"
        allowed_fields = {"type", "refs"} if value_type == "seriesList" else {"type", "ref"}
        self._reject_unknown_fields(value, allowed_fields, path=path, computation_id=computation_id)
        refs = value.get("refs") if value_type == "seriesList" else [value.get("ref")]
        if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
            raise ComputationConfigError("computation_input_type_mismatch", "seriesList refs must be an array.", path=path, computation_id=computation_id)
        normalized = tuple(str(ref or "").strip() for ref in refs)
        if not normalized or any(not ref.startswith(("bar.", "source.", "feature.")) for ref in normalized):
            raise ComputationConfigError(
                "computation_input_unknown",
                "Input refs must use bar.*, source.*, or feature.* namespaces.",
                path=path,
                computation_id=computation_id,
            )
        invalid_namespace = (
            any(ref.startswith("bar.") for ref in normalized)
            if source_version == "computation_transform.v1"
            else any(ref.startswith("source.") for ref in normalized)
        )
        if invalid_namespace:
            expected = "source.* or feature.*" if source_version == "computation_transform.v1" else "bar.* or feature.*"
            raise ComputationConfigError(
                "computation_input_namespace_invalid",
                f"Input refs for `{source_version}` must use {expected} namespaces.",
                path=path,
                computation_id=computation_id,
            )
        if value_type not in {"series", "seriesList"}:
            raise ComputationConfigError("computation_input_type_mismatch", f"Unsupported input reference type `{value_type}`.", path=path, computation_id=computation_id)
        return TypedReference(value_type=value_type, refs=normalized)

    def _dependencies_for_inputs(self, inputs: Mapping[str, TypedReference], alias_producers: Mapping[str, str], *, index: int, computation_id: str) -> tuple[str, ...]:
        dependencies: set[str] = set()
        for reference in inputs.values():
            for ref in reference.refs:
                if not ref.startswith("feature."):
                    continue
                alias = ref.removeprefix("feature.")
                producer = alias_producers.get(alias)
                if producer is None:
                    raise ComputationConfigError("computation_input_unknown", f"Unknown feature reference `{ref}`.", path=f"computations[{index}].inputs", computation_id=computation_id)
                dependencies.add(producer)
        return tuple(sorted(dependencies))

    def _compile_condition(self, raw_condition: Any, inputs: Mapping[str, TypedReference], all_aliases: set[str], alias_types: Mapping[str, str], *, index: int, computation_id: str) -> tuple[CompiledCondition, int]:
        condition = raw_condition if isinstance(raw_condition, Mapping) else {"type": "always"}
        condition_type = str(condition.get("type") or "").strip()
        if condition_type == "always":
            self._reject_unknown_fields(condition, {"type"}, path=f"computations[{index}].condition", computation_id=computation_id)
            return CompiledCondition("always"), 0
        if condition_type != "expression":
            raise ComputationConfigError("computation_config_invalid", f"Unknown condition type `{condition_type}`.", path=f"computations[{index}].condition.type", computation_id=computation_id)
        self._reject_unknown_fields(
            condition,
            {"type", "language", "expression", "onFalse", "onNull"},
            path=f"computations[{index}].condition",
            computation_id=computation_id,
        )
        expression = str(condition.get("expression") or "").strip()
        language = str(condition.get("language") or FORMULA_LANGUAGE_VERSION).strip()
        on_false = str(condition.get("onFalse") or "null").strip()
        on_null = str(condition.get("onNull") or "false").strip()
        if language != FORMULA_LANGUAGE_VERSION or on_false != "null" or on_null not in {"false", "fail"}:
            raise ComputationConfigError("computation_config_invalid", "Condition requires feature_formula.v2, onFalse=null and onNull=false|fail.", path=f"computations[{index}].condition", computation_id=computation_id)
        try:
            tree, analysis = self._compile_expression(expression, inputs, all_aliases, alias_types, legacy=False, feature_name=f"{computation_id}_condition")
        except (ValueError, FormulaFeatureCompilationError) as exc:
            raise ComputationConfigError("formula_parse_invalid", str(exc), path=f"computations[{index}].condition.expression", computation_id=computation_id) from exc
        if analysis.get("outputType") != "boolean":
            raise ComputationConfigError("computation_input_type_mismatch", "Condition expression must return boolean.", path=f"computations[{index}].condition.expression", computation_id=computation_id)
        return CompiledCondition("expression", expression, tree, on_null), int(analysis.get("minimumWarmupBars") or 0)

    def _compile_expression(self, expression: str, inputs: Mapping[str, TypedReference], all_aliases: set[str], alias_types: Mapping[str, str], *, legacy: bool, feature_name: str) -> tuple[ast.Expression, dict[str, Any]]:
        tree = ast.parse(expression, mode="eval")
        if not legacy:
            tree = ast.fix_missing_locations(_InputNamespaceTransformer(set(inputs)).visit(tree))
        rendered = ast.unparse(tree)
        symbols = [f"__input_{name}" for name in inputs]
        symbol_types = dict(alias_types)
        for name, reference in inputs.items():
            ref = reference.refs[0] if reference.refs else ""
            alias = ref.removeprefix("feature.") if ref.startswith("feature.") else ""
            raw_field = ref.split(".", 1)[1] if ref.startswith(("bar.", "source.")) else ""
            symbol_types[f"__input_{name}"] = (
                alias_types.get(alias, "unknown")
                if alias
                else formula_feature_field_type(raw_field) or "unknown"
            )
        config = {
            "features": [{"outputs": sorted(all_aliases | set(symbols))}],
            "featureTypes": symbol_types,
        }
        analysis = analyze_formula_feature(config, f"__analysis_{feature_name}", rendered)
        return tree, analysis

    def _topological_order(self, computations: Sequence[CompiledComputation], alias_producers: Mapping[str, str]) -> list[CompiledComputation]:
        by_id = {item.computation_id: item for item in computations}
        incoming = {item.computation_id: set(item.dependencies) for item in computations}
        outgoing: dict[str, set[str]] = defaultdict(set)
        for item in computations:
            for dependency in item.dependencies:
                outgoing[dependency].add(item.computation_id)
        order_index = {item.computation_id: index for index, item in enumerate(computations)}
        ready = sorted((item_id for item_id, deps in incoming.items() if not deps), key=order_index.__getitem__)
        ordered: list[CompiledComputation] = []
        while ready:
            current = ready.pop(0)
            ordered.append(by_id[current])
            for dependent in sorted(outgoing[current], key=order_index.__getitem__):
                incoming[dependent].discard(current)
                if not incoming[dependent] and dependent not in {item.computation_id for item in ordered} and dependent not in ready:
                    ready.append(dependent)
            ready.sort(key=order_index.__getitem__)
        if len(ordered) != len(computations):
            cycle = sorted(item_id for item_id, deps in incoming.items() if deps)
            raise ComputationConfigError("feature_kernel_dependency_cycle", f"Computation dependency cycle: {', '.join(cycle)}.", path="computations")
        return ordered

    @staticmethod
    def _reject_unknown_fields(
        value: Mapping[str, Any],
        allowed: set[str],
        *,
        path: str,
        computation_id: str,
    ) -> None:
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ComputationConfigError(
                "computation_config_invalid",
                f"Unknown fields: {', '.join(unknown)}.",
                path=f"{path}.{unknown[0]}",
                computation_id=computation_id,
            )


__all__ = ["ComputationCompiler"]

