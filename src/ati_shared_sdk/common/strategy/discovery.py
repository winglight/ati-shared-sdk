"""Utilities for discovering strategy templates from Python packages."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
from pathlib import Path
import sys
from types import ModuleType
from typing import Iterable, Type

from .base import BaseStrategy
from .code_validation import source_matches_validation, validate_strategy_file

LOGGER = logging.getLogger(__name__)

__all__ = ["discover_strategy_templates"]


def _validated_import(module_name: str, path: Path) -> ModuleType | None:
    validation = validate_strategy_file(path, module_name)
    if not validation.valid or not source_matches_validation(validation):
        return None
    try:
        importlib.invalidate_caches()
        existing = sys.modules.get(module_name)
        if existing is not None:
            return importlib.reload(existing)
        return importlib.import_module(module_name)
    except Exception as exc:
        LOGGER.exception("Failed to import validated strategy module '%s': %s", module_name, exc)
        return None


def _iter_modules(package: str) -> Iterable[tuple[ModuleType, frozenset[str]]]:
    """Yield all modules contained within ``package``.

    The function attempts to import ``package`` and walk through any nested
    submodules.  Import errors are logged and skipped so a single faulty module
    does not prevent other templates from being discovered.
    """

    try:
        root_spec = importlib.util.find_spec(package)
    except (ImportError, ModuleNotFoundError, AttributeError):
        root_spec = None
    if root_spec is None:
        LOGGER.warning("Strategy template package '%s' was not found", package)
        return
    root_origin = getattr(root_spec, "origin", None)
    if not isinstance(root_origin, str) or not root_origin.endswith(".py"):
        LOGGER.warning("Strategy template package '%s' has no Python source", package)
        return
    root_validation = validate_strategy_file(Path(root_origin), package)
    if not root_validation.valid or not source_matches_validation(root_validation):
        return
    root = _validated_import(package, Path(root_origin))
    if root is None:
        return
    yield root, frozenset(root_validation.strategy_classes)

    package_path = getattr(root, "__path__", None)
    if package_path is None:
        return

    candidates: list[tuple[Path, str, bool]] = []
    for raw_root in package_path:
        package_root = Path(raw_root)
        for path in package_root.rglob("*.py"):
            relative = path.relative_to(package_root)
            if path == Path(root_origin) or "__pycache__" in relative.parts:
                continue
            if any(part.startswith(".") for part in relative.parts):
                continue
            is_package = relative.name == "__init__.py"
            module_parts = relative.parent.parts if is_package else relative.with_suffix("").parts
            module_name = ".".join((package, *module_parts)) if module_parts else package
            candidates.append((path, module_name, is_package))
    candidates.sort(key=lambda item: (len(item[0].parts), not item[2], str(item[0])))

    rejected_packages: set[str] = set()
    for path, module_name, is_package in candidates:
        if any(
            module_name == rejected or module_name.startswith(rejected + ".")
            for rejected in rejected_packages
        ):
            continue
        validation = validate_strategy_file(path, module_name)
        if not validation.valid or not source_matches_validation(validation):
            if is_package:
                rejected_packages.add(module_name)
            continue
        module = _validated_import(module_name, path)
        if module is not None:
            yield module, frozenset(validation.strategy_classes)
        elif is_package:
            rejected_packages.add(module_name)


def discover_strategy_templates(package: str) -> list[Type[BaseStrategy]]:
    """Return concrete strategy template classes available in ``package``.

    Includes subclasses of :class:`StrategyTemplate` and any other
    :class:`BaseStrategy` subclasses that expose a non-empty
    ``strategy_type`` attribute. This ensures built-in streaming strategies
    such as ``CandleSubscriptionStrategy`` are also discoverable.
    """

    discovered: list[Type[BaseStrategy]] = []
    seen: set[Type[BaseStrategy]] = set()
    for module, valid_class_names in _iter_modules(package):
        for candidate in vars(module).values():
            if not inspect.isclass(candidate):
                continue
            if not issubclass(candidate, BaseStrategy):
                continue
            if candidate is BaseStrategy:
                continue
            if candidate.__module__ != module.__name__:
                continue
            if candidate.__name__ not in valid_class_names:
                continue
            identifier = getattr(candidate, "strategy_type", "") or ""
            if not identifier:
                continue
            if candidate in seen:
                continue
            seen.add(candidate)
            discovered.append(candidate)
    discovered.sort(
        key=lambda candidate: (
            getattr(inspect.getmodule(candidate), "__name__", ""),
            candidate.__name__,
        )
    )
    return discovered
