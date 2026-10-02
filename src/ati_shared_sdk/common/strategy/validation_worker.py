"""Isolated runtime probe for externally supplied strategy modules."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import inspect
import io
import json
from pathlib import Path
import sys
import types
from typing import Any, Mapping

from .base import BaseStrategy


def _instantiate(candidate: type[BaseStrategy], identifier: str) -> BaseStrategy:
    return candidate(  # type: ignore[call-arg]
        name=identifier,
        description=identifier,
        runtime_config=None,
        enabled=False,
    )


def _probe(path: Path, module_name: str) -> dict[str, Any]:
    source = path.read_text(encoding="utf-8")
    code = compile(source, str(path), "exec", dont_inherit=True)
    module = types.ModuleType(module_name)
    module.__file__ = str(path)
    is_package = path.name == "__init__.py"
    module.__package__ = module_name if is_package else module_name.rpartition(".")[0]
    if is_package:
        module.__path__ = [str(path.parent)]  # type: ignore[attr-defined]
    module.__spec__ = None
    sys.modules[module_name] = module
    exec(code, module.__dict__)

    valid_classes: list[str] = []
    seen_classes: set[type[BaseStrategy]] = set()
    for candidate in vars(module).values():
        if not inspect.isclass(candidate) or candidate in seen_classes:
            continue
        seen_classes.add(candidate)
        if candidate is BaseStrategy or candidate.__module__ != module_name:
            continue
        if not issubclass(candidate, BaseStrategy) or inspect.isabstract(candidate):
            continue
        identifier = getattr(candidate, "strategy_type", "")
        if not isinstance(identifier, str) or not identifier.strip():
            continue
        instance = _instantiate(candidate, identifier.strip())
        definitions = instance.get_parameter_definitions()
        if not isinstance(definitions, Mapping):
            raise TypeError(
                f"{candidate.__qualname__}.get_parameter_definitions() must return a mapping"
            )
        for hook_name in ("on_start", "on_stop", "on_market_event"):
            if not callable(getattr(instance, hook_name, None)):
                raise TypeError(f"{candidate.__qualname__}.{hook_name} must be callable")
        valid_classes.append(candidate.__name__)
    return {"valid": True, "strategy_classes": valid_classes}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("module")
    args = parser.parse_args()
    captured = io.StringIO()
    try:
        with redirect_stdout(captured), redirect_stderr(captured):
            result = _probe(args.path, args.module)
    except BaseException as exc:
        result = {
            "valid": False,
            "strategy_classes": [],
            "error_type": type(exc).__name__,
            "error": str(exc) or repr(exc),
        }
    result["output"] = captured.getvalue()[-2000:]
    sys.__stdout__.write(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
