"""Bounded, attempt-owned compilation reuse for trusted runtime consumers.

Public ``ComputationCompiler.compile`` still returns independently owned plans.
Only audited runtime readers use this module: a borrowed plan and its mutable
AST/maps must never be changed or exposed to callers. No source rows, feature
outputs, indicator state, or durable checkpoints belong in this cache.
"""

from __future__ import annotations

import ast
import json
import math
import sys
import threading
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import is_dataclass
from types import MethodType
from typing import TYPE_CHECKING, Any, TypeVar

from . import computation_compiler as compiler_module
from .computation_compiler import ComputationCompiler
from .computation_contracts import CompiledComputationPlan
from .runtime_catalog_cache import runtime_catalog_token

if TYPE_CHECKING:
    from ati_shared_sdk.common.strategy_semantics.state_machine import CompiledStateMachineProgram


_Plan = TypeVar("_Plan")
# A normal wide graph can borrow more than eight distinct plans per page.
# Retain that working set; the independent byte/AST caps below remain hard.
_MAX_ENTRIES = 64
_MAX_KEY_BYTES = 128 * 1024
_MAX_CONFIG_ITEMS = 16_384
_MAX_CONFIG_DEPTH = 64
_MAX_PLAN_AST_NODES = 16_384
_MAX_TOTAL_AST_NODES = 32_768
_MAX_CACHE_BYTES = 16 * 1024 * 1024


def _config_snapshot(config: Any) -> str | None:
    """Lossless JSON only; unsupported objects retain the ordinary compiler.

    Bound traversal before allocating the serialized key. Preserve dict order,
    exact scalar types, and signed zero; tuples, custom mappings, non-string
    keys, cycles, and non-finite floats must not be normalized into cache hits.
    """
    if (
        type(config) is not dict
        or type(config.get("version")) is not str
        or config["version"] not in {"indicator_pack.v3", "computation_transform.v1"}
    ):
        return None
    items = config.get("computations")
    if type(items) is not list or not items or len(items) > _MAX_CONFIG_ITEMS:
        return None
    if any(
        type(item) is not dict or type(item.get("kind")) is not str or item["kind"] not in {"formula", "indicator"}
        for item in items
    ):
        return None
    return _json_snapshot(config)


def _json_snapshot(config: Any) -> str | None:
    """Bounded, order- and type-preserving JSON for trusted compile inputs."""
    active: set[int] = set()
    count = 0
    characters = 0

    def visit(value: Any, depth: int = 0) -> bool:
        nonlocal count, characters
        count += 1
        if count > _MAX_CONFIG_ITEMS or depth > _MAX_CONFIG_DEPTH:
            return False
        kind = type(value)
        if kind is str:
            characters += len(value)
            return characters <= _MAX_KEY_BYTES
        if value is None or kind is bool:
            return True
        if kind is int:
            return value.bit_length() <= 4096
        if kind is float:
            return math.isfinite(value)
        if kind not in (dict, list) or id(value) in active:
            return False
        active.add(id(value))
        if kind is dict:
            valid = all(
                type(key) is str and visit(key, depth + 1) and visit(item, depth + 1)
                for key, item in value.items()
            )
        else:
            valid = all(visit(item, depth + 1) for item in value)
        active.remove(id(value))
        return valid

    try:
        if not visit(config):
            return None
        snapshot = json.dumps(config, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        return snapshot if len(snapshot) <= _MAX_KEY_BYTES else None
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None


def _default_compiler(compiler: ComputationCompiler) -> bool:
    # Subclasses, custom registries, and instance-level compiler extensions
    # retain their original call path and mutable-object ownership.
    if type(compiler) is not ComputationCompiler or set(vars(compiler)) != {
        "_indicator_registry",
        "_kind_compilers",
    }:
        return False
    if compiler._indicator_registry is not compiler_module.INDICATOR_REGISTRY:
        return False
    handlers = compiler._kind_compilers
    if type(handlers) is not dict or set(handlers) != {"indicator", "formula"}:
        return False
    return all(
        type(handlers[kind]) is MethodType
        and handlers[kind].__self__ is compiler
        and handlers[kind].__func__ is implementation
        for kind, implementation in (
            ("indicator", ComputationCompiler._compile_indicator),
            ("formula", ComputationCompiler._compile_formula),
        )
    )


def _environment_key(cache: "_PlanCache") -> tuple[Any, ...]:
    from .feature_config_registry import get_computation_catalog

    fingerprint, catalogue_token = cache.catalog_fingerprint(get_computation_catalog)
    return (
        compiler_module.INDICATOR_REGISTRY,
        fingerprint,
        compiler_module.FORMULA_LANGUAGE_VERSION,
        compiler_module.FORMULA_IMPLEMENTATION_NAME,
        compiler_module.FORMULA_IMPLEMENTATION_VERSION,
        ComputationCompiler.compile,
        ComputationCompiler._compile_formula,
        ComputationCompiler._compile_expression,
        ComputationCompiler._compile_indicator,
        compiler_module.canonicalize_indicator_pack_config,
        catalogue_token,
        catalogue_token is not None,
    )


def _entry_size(key: tuple[Any, ...], plan: Any) -> tuple[int, int]:
    """Count owned containers/AST/maps, conservatively per cache entry."""
    ast_nodes = 0
    seen: set[int] = set()
    pending: list[Any] = [key, plan]
    total = 0
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        total += sys.getsizeof(value)
        if isinstance(value, ast.AST):
            ast_nodes += 1
        if total > _MAX_CACHE_BYTES or ast_nodes > min(_MAX_PLAN_AST_NODES, _MAX_TOTAL_AST_NODES):
            break
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, (list, tuple, set, frozenset)):
            pending.extend(value)
        elif isinstance(value, ast.AST) or (is_dataclass(value) and not isinstance(value, type)):
            pending.append(vars(value))
        # Registry/method references are existing process-owned objects, not
        # recursively owned cache contents. Cached plans never hold runtime state.
    return total, ast_nodes


class _PlanCache:
    def __init__(self) -> None:
        self.entries: OrderedDict[tuple[Any, ...], tuple[Any, int, int]] = OrderedDict()
        self.lock = threading.RLock()
        self.closed = False
        self.bytes = 0
        self.ast_nodes = 0
        # Single bounded catalogue observation, never a process-global cache.
        self.catalog_observation: tuple[Any, str, object] | None = None

    def catalog_fingerprint(self, getter: Any) -> tuple[str, Any]:
        from .feature_config_registry import get_execution_computation_catalog
        token = runtime_catalog_token()
        if token is None:
            # Custom/dynamic implementations retain their original observation.
            return get_execution_computation_catalog(getter)["fingerprint"], None
        with self.lock:
            observed = self.catalog_observation
            if not self.closed and observed is not None and observed[0] == token:
                return observed[1], observed[2]
        fingerprint = get_execution_computation_catalog(getter)["fingerprint"]
        # Do not publish a catalogue assembled across a mutation, or late work
        # from a cancelled attempt. Compilation is independently checked below.
        if runtime_catalog_token() == token:
            revision = object()
            size, _ = _entry_size((token, revision), fingerprint)
            if size <= min(_MAX_KEY_BYTES, _MAX_CACHE_BYTES):
                with self.lock:
                    if not self.closed:
                        # Concurrent equal observations share one revision; no
                        # large token is rehashed in every plan key.
                        observed = self.catalog_observation
                        if observed is not None and observed[:2] == (token, fingerprint):
                            return fingerprint, observed[2]
                        self.catalog_observation = (token, fingerprint, revision)
                        return fingerprint, revision
        return fingerprint, token

    def get(self, key: tuple[Any, ...]) -> Any:
        with self.lock:
            entry = None if self.closed else self.entries.get(key)
            if entry is None:
                return None
            self.entries.move_to_end(key)
            return entry[0]

    def put(self, key: tuple[Any, ...], plan: _Plan) -> _Plan:
        size, ast_nodes = _entry_size(key, plan)
        if size > _MAX_CACHE_BYTES or ast_nodes > min(_MAX_PLAN_AST_NODES, _MAX_TOTAL_AST_NODES):
            return plan
        with self.lock:
            if self.closed or _MAX_ENTRIES <= 0:
                return plan
            existing = self.entries.get(key)
            if existing is not None:
                self.entries.move_to_end(key)
                return existing[0]
            while self.entries and (
                len(self.entries) >= _MAX_ENTRIES
                or self.bytes + size > _MAX_CACHE_BYTES
                or self.ast_nodes + ast_nodes > _MAX_TOTAL_AST_NODES
            ):
                _, (_, old_size, old_nodes) = self.entries.popitem(last=False)
                self.bytes -= old_size
                self.ast_nodes -= old_nodes
            self.entries[key] = (plan, size, ast_nodes)
            self.bytes += size
            self.ast_nodes += ast_nodes
            return plan

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.entries.clear()
            self.bytes = self.ast_nodes = 0
            self.catalog_observation = None


_active_cache: ContextVar[_PlanCache | None] = ContextVar("runtime_computation_plans", default=None)


@contextmanager
def computation_plan_scope() -> Iterator[None]:
    """Own one fresh cache for an entire replay attempt, including its threads.

    ``asyncio.to_thread`` copies this context. Nested scopes always isolate
    separate runs; exiting restores the outer scope. Cancellation may leave a
    thread finishing, so close the old cache to prevent late insertion without
    invalidating a plan already borrowed by that thread.
    """
    cache = _PlanCache()
    token = _active_cache.set(cache)
    try:
        yield
    finally:
        cache.close()
        _active_cache.reset(token)


def compile_runtime_computation_plan(
    config: Mapping[str, Any], *, compiler: ComputationCompiler | None = None
) -> CompiledComputationPlan:
    """Borrow a read-only plan for audited internal runtime consumers only.

    Public compiler behavior is unchanged. A runtime borrower must not mutate
    this plan or return it to an external caller. Eligibility/key failures and
    compile errors keep the ordinary compiler path; errors are never cached.
    """
    compiler = ComputationCompiler() if compiler is None else compiler
    cache = _active_cache.get()
    if cache is None or cache.closed or not _default_compiler(compiler):
        return compiler.compile(config)
    snapshot = _config_snapshot(config)
    if snapshot is None:
        return compiler.compile(config)
    captured_config = json.loads(snapshot)
    has_indicator = any(item["kind"] == "indicator" for item in captured_config["computations"])
    try:
        environment = _environment_key(cache)
        ordinary_indicator = False
        if has_indicator:
            from ..strategy_semantics import indicator_kernels
            # The compiler global can be replaced independently of the catalogue
            # registry. Never use its token to bless a different custom registry.
            if (not environment[-1]
                    or compiler._indicator_registry is not indicator_kernels.INDICATOR_REGISTRY):
                ordinary_indicator = True
        key = (snapshot, *environment)
        hash(key)
    except Exception:
        # Never change an invalid config's original validation/error ordering.
        return compiler.compile(config)
    if ordinary_indicator:
        return compiler.compile(captured_config)
    cached = cache.get(key)
    if cached is not None:
        return cached
    # Compile precisely the snapshot that produced the key, not a mutable
    # caller dictionary that could have changed during catalogue inspection.
    plan = compiler.compile(captured_config)
    if plan.catalog_fingerprint != environment[1]:
        return plan
    try:
        if environment != _environment_key(cache):
            return plan
    except Exception:
        return plan
    # Compile outside the lock: cancellation/cleanup never waits on parsing.
    # Concurrent first misses may compile twice, but insertion shares one plan.
    return cache.put(key, plan)


def _state_machine_environment_key() -> tuple[Any, ...]:
    from ati_shared_sdk.common.strategy_semantics import state_machine, window_dsl

    return (
        state_machine.compile_state_machine_config,
        state_machine.STATE_MACHINE_VERSION,
        state_machine.MARKET_CLOCK_VERSION,
        state_machine.WINDOW_DSL_VERSION,
        frozenset(state_machine.WINDOW_FUNCTIONS),
        state_machine.compile_expression,
        state_machine.compile_window_program,
        state_machine.expression_required_lookback,
        state_machine.expression_requires_unbounded_history,
        window_dsl.WINDOW_DSL_VERSION,
        frozenset(window_dsl.WINDOW_FUNCTIONS),
        window_dsl.compile_expression,
        window_dsl.compile_window_program,
    )


def _features_snapshot(features: Any) -> tuple[str, Any] | None:
    if features is None:
        return "null", None
    kind = type(features)
    if kind not in (list, tuple, set, frozenset) or len(features) > _MAX_CONFIG_ITEMS:
        return None
    if any(type(value) is not str for value in features):
        return None
    if sum(len(value) for value in features) > _MAX_KEY_BYTES:
        return None
    # Sets have no order contract. Sequence order/type remains in the key even
    # though today's compiler only uses the set of names for validation.
    values = sorted(features) if kind in (set, frozenset) else list(features)
    snapshot = _json_snapshot([kind.__name__, values])
    return (snapshot, kind(values)) if snapshot is not None else None


def compile_runtime_state_machine_program(
    config: Mapping[str, Any],
    *,
    available_features: Sequence[str] | frozenset[str] | set[str] | None = None,
) -> CompiledStateMachineProgram:
    """Borrow a state-machine program for internal read-only planning only.

    Do not return it through a public runtime plan or retain it in an engine's
    cross-run cache. Machine state and checkpoints are never cached here.
    """
    from ati_shared_sdk.common.strategy_semantics import state_machine

    compile_program = state_machine.compile_state_machine_config
    cache = _active_cache.get()
    if cache is None or cache.closed or type(config) is not dict:
        return compile_program(config, available_features=available_features)
    if type(config.get("version")) is not str or config["version"] != "feature_state_machine.v1":
        return compile_program(config, available_features=available_features)
    snapshot = _json_snapshot(config)
    features = _features_snapshot(available_features)
    if snapshot is None or features is None or len(snapshot) + len(features[0]) > _MAX_KEY_BYTES:
        return compile_program(config, available_features=available_features)
    try:
        environment = _state_machine_environment_key()
        key = ("state_machine", snapshot, features[0], *environment)
        hash(key)
    except Exception:
        return compile_program(config, available_features=available_features)
    cached = cache.get(key)
    if cached is not None:
        return cached
    program = compile_program(json.loads(snapshot), available_features=features[1])
    try:
        if environment != _state_machine_environment_key():
            return program
    except Exception:
        return program
    return cache.put(key, program)


__all__ = [
    "computation_plan_scope",
    "compile_runtime_computation_plan",
    "compile_runtime_state_machine_program",
]

