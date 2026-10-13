"""Typed contracts shared by all indicator implementations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ati_shared_sdk.common.history_requirements import HistoryRequirement


_MISSING = object()


@dataclass(frozen=True)
class InputPortDefinition:
    name: str
    data_type: str = "series<number>"
    required: bool = True
    default_ref: str | None = None
    multiple: bool = False
    allowed_refs: tuple[str, ...] = ()
    title: str = ""
    title_zh: str = ""
    description: str = ""
    description_zh: str = ""

    def as_dict(self) -> dict[str, Any]:
        description = self.description or f"Input series for port `{self.name}`."
        description_zh = self.description_zh or f"端口 `{self.name}` 的输入序列。"
        return {
            "name": self.name,
            "dataType": self.data_type,
            "required": self.required,
            "defaultRef": self.default_ref,
            "multiple": self.multiple,
            "allowedRefs": list(self.allowed_refs),
            "title": self.title or self.name,
            "titleZh": self.title_zh or self.title or self.name,
            "description": description,
            "descriptionZh": description_zh,
        }


@dataclass(frozen=True)
class ParameterDefinition:
    name: str
    value_type: str
    default: Any = _MISSING
    minimum: float | int | None = None
    exclusive_minimum: float | int | None = None
    maximum: float | int | None = None
    enum: tuple[Any, ...] = ()
    title: str = ""
    title_zh: str = ""
    description: str = ""
    description_zh: str = ""
    unit: str | None = None
    advanced: bool = False
    control: str | None = None

    @property
    def has_default(self) -> bool:
        return self.default is not _MISSING

    def as_dict(self) -> dict[str, Any]:
        description = self.description or f"Configuration parameter `{self.name}`."
        description_zh = self.description_zh or f"配置参数 `{self.name}`。"
        result: dict[str, Any] = {
            "name": self.name,
            "type": self.value_type,
            "required": not self.has_default,
            "title": self.title or self.name,
            "titleZh": self.title_zh or self.title or self.name,
            "description": description,
            "descriptionZh": description_zh,
            "advanced": self.advanced,
            "control": self.control or _default_control(self.value_type, bool(self.enum)),
        }
        if self.has_default:
            result["default"] = self.default
        if self.minimum is not None:
            result["minimum"] = self.minimum
        if self.exclusive_minimum is not None:
            result["exclusiveMinimum"] = self.exclusive_minimum
        if self.maximum is not None:
            result["maximum"] = self.maximum
        if self.enum:
            result["enum"] = list(self.enum)
        if self.unit:
            result["unit"] = self.unit
        return result


@dataclass(frozen=True)
class OutputPortDefinition:
    name: str
    data_type: str = "series<number|null>"
    default_alias: str = ""
    nullable: bool = True
    title: str = ""
    title_zh: str = ""
    description: str = ""
    description_zh: str = ""
    unit: str | None = None

    def as_dict(self) -> dict[str, Any]:
        description = self.description or f"Computed output port `{self.name}`."
        description_zh = self.description_zh or f"计算输出端口 `{self.name}`。"
        result = {
            "name": self.name,
            "dataType": self.data_type,
            "defaultAlias": self.default_alias or self.name,
            "nullable": self.nullable,
            "title": self.title or self.name,
            "titleZh": self.title_zh or self.title or self.name,
            "description": description,
            "descriptionZh": description_zh,
            "rowCardinality": "anchor",
            "clock": "inherit",
        }
        if self.unit:
            result["unit"] = self.unit
        return result


@dataclass(frozen=True)
class IndicatorDefinition:
    name: str
    version: str
    title: str
    title_zh: str
    description: str
    description_zh: str
    category: str
    input_ports: tuple[InputPortDefinition, ...]
    parameters: tuple[ParameterDefinition, ...]
    output_ports: tuple[OutputPortDefinition, ...]
    aliases: tuple[str, ...] = ()
    deprecated: bool = False
    compatibility: str = "indicator_pack.v3"
    hidden: bool = False

    def default_instance(self) -> dict[str, Any]:
        inputs = {
            port.name: (
                {"type": "seriesList", "refs": [port.default_ref]}
                if port.multiple
                else {"type": "series", "ref": port.default_ref}
            )
            for port in self.input_ports
            if port.default_ref is not None
        }
        return {
            "id": self.name,
            "kind": "indicator",
            "implementation": {"name": self.name, "version": self.version},
            "inputs": inputs,
            "parameters": {
                item.name: item.default for item in self.parameters if item.has_default
            },
            "condition": {"type": "always"},
            "outputs": {
                port.name: port.default_alias or port.name for port in self.output_ports
            },
        }

    def as_catalog_item(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "kind": "indicator",
            "title": self.title,
            "titleZh": self.title_zh,
            "description": self.description,
            "descriptionZh": self.description_zh,
            "category": self.category,
            "aliases": list(self.aliases),
            "deprecated": self.deprecated,
            "compatibility": self.compatibility,
            "inputs": [item.as_dict() for item in self.input_ports],
            "parameters": [item.as_dict() for item in self.parameters],
            "outputs": [item.as_dict() for item in self.output_ports],
            "defaultInstance": self.default_instance(),
        }


@dataclass
class KernelExecutionContext:
    rows: Sequence[Mapping[str, Any]]
    variables: Mapping[str, Any]
    node_config: Mapping[str, Any]
    _cache: dict[tuple[Any, ...], Any] = field(default_factory=dict)
    replay_state: dict[Any, Any] | None = None

    def memoize(self, key: tuple[Any, ...], factory: Callable[[], Any]) -> Any:
        if key not in self._cache:
            self._cache[key] = factory()
        return self._cache[key]

    def cached(self, key: tuple[Any, ...]) -> Any | None:
        return self._cache.get(key)


class IndicatorKernel:
    definition: IndicatorDefinition

    def catalog_metadata(self) -> Mapping[str, Any]:
        """Optional implementation-owned version, clock and quality contract."""
        return {}

    def validate_configuration(
        self,
        inputs: Mapping[str, Any],
        parameters: Mapping[str, Any],
    ) -> None:
        """Validate relationships that cannot be expressed by scalar field metadata."""

    def required_history(self, parameters: Mapping[str, Any]) -> HistoryRequirement:
        candidates = [
            int(value)
            for name, value in parameters.items()
            if name.lower() in {
                "length",
                "lookback",
                "fastlength",
                "slowlength",
                "signallength",
                "atrlength",
                "channellength",
                "averagelength",
                "maxbarsback",
                "pivlen",
                "warmupbars",
            }
            and isinstance(value, int)
            and not isinstance(value, bool)
        ]
        return HistoryRequirement.bars(max(candidates, default=0))

    def compute(
        self,
        context: KernelExecutionContext,
        inputs: Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]],
        parameters: Mapping[str, Any],
    ) -> Mapping[str, Sequence[Any]]:
        raise NotImplementedError


def validate_and_materialize_parameters(
    definition: IndicatorDefinition,
    supplied: Mapping[str, Any],
    *,
    apply_defaults: bool,
) -> dict[str, Any]:
    definitions = {item.name: item for item in definition.parameters}
    unknown = sorted(set(supplied) - set(definitions))
    if unknown:
        raise ValueError(f"Unknown parameters for {definition.name}: {', '.join(unknown)}.")
    result: dict[str, Any] = {}
    for name, item in definitions.items():
        if name in supplied:
            value = supplied[name]
        elif apply_defaults and item.has_default:
            value = item.default
        elif item.has_default:
            raise ValueError(f"Parameter `{name}` must be materialized for {definition.name}.")
        else:
            raise ValueError(f"Parameter `{name}` is required for {definition.name}.")
        _validate_parameter_value(item, value)
        result[name] = value
    return result


def _validate_parameter_value(definition: ParameterDefinition, value: Any) -> None:
    expected = definition.value_type
    valid = {
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "object": isinstance(value, Mapping),
    }.get(expected, True)
    if not valid:
        raise ValueError(f"Parameter `{definition.name}` must be {expected}.")
    if definition.enum and value not in definition.enum:
        raise ValueError(f"Parameter `{definition.name}` must be one of {definition.enum}.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if definition.minimum is not None and value < definition.minimum:
            raise ValueError(f"Parameter `{definition.name}` must be >= {definition.minimum}.")
        if definition.exclusive_minimum is not None and value <= definition.exclusive_minimum:
            raise ValueError(f"Parameter `{definition.name}` must be > {definition.exclusive_minimum}.")
        if definition.maximum is not None and value > definition.maximum:
            raise ValueError(f"Parameter `{definition.name}` must be <= {definition.maximum}.")


def _default_control(value_type: str, has_enum: bool) -> str:
    if has_enum:
        return "select"
    return {
        "integer": "number",
        "number": "number",
        "boolean": "boolean",
        "object": "json",
    }.get(value_type, "text")


__all__ = [
    "IndicatorDefinition",
    "IndicatorKernel",
    "InputPortDefinition",
    "KernelExecutionContext",
    "OutputPortDefinition",
    "ParameterDefinition",
    "validate_and_materialize_parameters",
]

