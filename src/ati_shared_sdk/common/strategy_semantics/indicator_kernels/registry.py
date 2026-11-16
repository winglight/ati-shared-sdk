"""Explicit indicator registry; configuration can never import executable code."""

from __future__ import annotations

from copy import deepcopy

from .base import IndicatorDefinition, IndicatorKernel


class IndicatorRegistry:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], IndicatorKernel] = {}

    def register(self, kernel: IndicatorKernel) -> None:
        definition = kernel.definition
        key = (definition.name, definition.version)
        if key in self._items:
            raise ValueError(f"Duplicate indicator implementation {definition.name}@{definition.version}.")
        self._items[key] = kernel

    def resolve(self, name: str, version: str) -> IndicatorKernel:
        key = (str(name).strip(), str(version).strip())
        try:
            return self._items[key]
        except KeyError as exc:
            raise ValueError(f"Unknown indicator implementation {key[0]}@{key[1]}.") from exc

    def definitions(self, *, include_hidden: bool = False) -> tuple[IndicatorDefinition, ...]:
        return tuple(
            kernel.definition
            for _, kernel in sorted(self._items.items())
            if include_hidden or not kernel.definition.hidden
        )

    @staticmethod
    def _default_instance(instance: dict, node_type: str) -> dict:
        result = deepcopy(instance)
        namespace = 'source.' if node_type == 'feature.computation_transform' else 'bar.'
        def project(ref):
            return namespace + ref.split('.', 1)[1] if ref.startswith(('bar.', 'source.')) else ref
        for binding in result['inputs'].values():
            if binding.get('type') == 'series':
                binding['ref'] = project(binding['ref'])
            elif binding.get('type') == 'seriesList':
                binding['refs'] = [project(ref) for ref in binding['refs']]
        return result

    def catalog(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        for definition in self.definitions():
            kernel = self.resolve(definition.name, definition.version)
            item = definition.as_catalog_item()
            defaults = {
                parameter.name: parameter.default
                for parameter in definition.parameters
                if parameter.has_default
            }
            item["requiredHistory"] = kernel.required_history(defaults).as_dict(
                config_dependent=True
            )
            item["availability"] = {
                "rowCardinality": "anchor",
                "clock": "inherit",
                "batch": True,
                "streaming": False,
            }
            item.update(kernel.catalog_metadata())
            items.append(item)
        return items

    def __len__(self) -> int:
        return len(self._items)


INDICATOR_REGISTRY = IndicatorRegistry()
_REGISTERED = False


def register_builtin_indicators() -> IndicatorRegistry:
    global _REGISTERED
    if _REGISTERED:
        return INDICATOR_REGISTRY
    from . import builtins

    for kernel in builtins.BUILTIN_INDICATOR_KERNELS:
        INDICATOR_REGISTRY.register(kernel)
    _REGISTERED = True
    return INDICATOR_REGISTRY


__all__ = ["INDICATOR_REGISTRY", "IndicatorRegistry", "register_builtin_indicators"]

