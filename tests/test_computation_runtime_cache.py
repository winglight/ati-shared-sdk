"""Attempt-scoped runtime borrowing must not alter public compiler ownership."""

import asyncio
import ast
import copy
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import IndicatorRegistry
from ati_shared_sdk.common.workflow_runtime import computation_compiler as compiler_module
from ati_shared_sdk.common.workflow_runtime import computation_runtime_cache as cache_module
from ati_shared_sdk.common.workflow_runtime import feature_config_registry
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_contracts import ComputationConfigError
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import (
    compile_runtime_computation_plan,
    computation_plan_scope,
)


def config(expression="input.close > 1"):
    return {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "positive",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {"close": {"type": "series", "ref": "bar.close"}},
                "parameters": {"language": "feature_formula.v2", "expression": expression},
                "outputs": {"value": "positive"},
                "condition": {"type": "always"},
            }
        ],
    }


@pytest.fixture
def compile_calls(monkeypatch):
    calls = []
    original = ComputationCompiler.compile

    def observed(self, value):
        calls.append(value)
        return original(self, value)

    monkeypatch.setattr(ComputationCompiler, "compile", observed)
    return calls


def test_internal_hits_public_ast_isolation_and_execution_parity(compile_calls):
    source = config()
    original = copy.deepcopy(source)
    with computation_plan_scope():
        first = compile_runtime_computation_plan(source)
        tree = ast.dump(first.computations[0].formula_tree, include_attributes=True)
        for _ in range(5):
            assert compile_runtime_computation_plan(copy.deepcopy(source)) is first
            feature_config_registry.validate_node_config_template("feature.indicator_pack", source)
        assert len(compile_calls) == 1
        public = ComputationCompiler().compile(source)
        assert public is not first
        assert public.computations[0].formula_tree is not first.computations[0].formula_tree
        public.computations[0].formula_tree.body.comparators[0].value = 999
        public.computations[0].outputs["value"] = "changed"
        public.canonical_config["computations"].clear()
        assert ast.dump(first.computations[0].formula_tree, include_attributes=True) == tree
        assert first.computations[0].outputs == {"value": "positive"}
        assert first.canonical_config == original
        rows = [{"timestamp": "2026-01-01T00:00:00+00:00", "close": 2}]
        result = ComputationExecutor().execute(first, rows, variables={}, node_config=source)
        assert result.feature_rows[0]["positive"] is True
        assert ast.dump(first.computations[0].formula_tree, include_attributes=True) == tree
    outside = compile_runtime_computation_plan(source)
    assert outside is not first
    assert outside.computations[0].formula_tree is not first.computations[0].formula_tree
    with computation_plan_scope():
        other_run = compile_runtime_computation_plan(source)
        assert other_run is not first
        assert other_run.computations[0].formula_tree is not first.computations[0].formula_tree
    assert source == original


def test_config_changes_and_dict_order_are_not_normalized_into_hits():
    source = config()
    with computation_plan_scope():
        first = compile_runtime_computation_plan(source)
        source["computations"][0]["parameters"]["expression"] = "input.close > 2"
        second = compile_runtime_computation_plan(source)
        assert second is not first and second.fingerprint != first.fingerprint
        source["computations"][0]["parameters"]["expression"] = "input.close > 1"
        assert compile_runtime_computation_plan(source) is first
        reordered = dict(reversed(list(source.items())))
        third = compile_runtime_computation_plan(reordered)
        assert third is not first
        assert list(third.canonical_config) == list(reordered)


def test_catalogue_changes_invalidate_successful_plans(monkeypatch):
    original = feature_config_registry.get_computation_catalog
    revision = ["one"]

    def catalogue():
        result = original()
        result["fingerprint"] += revision[0]
        return result

    monkeypatch.setattr(feature_config_registry, "get_computation_catalog", catalogue)
    with computation_plan_scope():
        first = compile_runtime_computation_plan(config())
        revision[0] = "two"
        second = compile_runtime_computation_plan(config())
        assert first is not second
        assert first.catalog_fingerprint != second.catalog_fingerprint
        revision[0] = "one"
        assert compile_runtime_computation_plan(config()) is first


def test_language_and_implementation_changes_do_not_reuse_old_validation(monkeypatch):
    with computation_plan_scope():
        first = compile_runtime_computation_plan(config())
        for name in ("FORMULA_LANGUAGE_VERSION", "FORMULA_IMPLEMENTATION_VERSION"):
            with monkeypatch.context() as changed:
                changed.setattr(compiler_module, name, "future-version")
                with pytest.raises(ComputationConfigError) as error:
                    compile_runtime_computation_plan(config())
                assert error.value.code == "formula_language_unknown"
            assert compile_runtime_computation_plan(config()) is first


def test_default_registry_identity_is_part_of_key(monkeypatch):
    with computation_plan_scope():
        first = compile_runtime_computation_plan(config())
        registry = IndicatorRegistry()
        with monkeypatch.context() as changed:
            changed.setattr(compiler_module, "INDICATOR_REGISTRY", registry)
            compiler = ComputationCompiler(indicator_registry=registry)
            second = compile_runtime_computation_plan(config(), compiler=compiler)
            assert second is not first
            assert compile_runtime_computation_plan(config(), compiler=compiler) is second
        assert compile_runtime_computation_plan(config()) is first


def test_custom_compilers_registries_and_instance_handlers_bypass(compile_calls):
    class CustomCompiler(ComputationCompiler):
        pass

    custom_handler = ComputationCompiler()
    original_handler = custom_handler._kind_compilers["formula"]
    custom_handler._kind_compilers["formula"] = lambda *a, **kw: original_handler(*a, **kw)
    candidates = [
        CustomCompiler(),
        ComputationCompiler(indicator_registry=IndicatorRegistry()),
        custom_handler,
    ]
    with computation_plan_scope():
        for compiler in candidates:
            first = compile_runtime_computation_plan(config(), compiler=compiler)
            second = compile_runtime_computation_plan(config(), compiler=compiler)
            assert first is not second
        assert not cache_module._active_cache.get().entries
    assert len(compile_calls) == 6


def test_invalid_configs_keep_exact_errors_and_are_not_cached(compile_calls):
    invalid = config()
    invalid["computations"][0]["unexpected"] = True
    with pytest.raises(ComputationConfigError) as reference:
        ComputationCompiler().compile(invalid)
    with computation_plan_scope():
        for _ in range(2):
            with pytest.raises(ComputationConfigError) as actual:
                compile_runtime_computation_plan(invalid)
            assert (str(actual.value), actual.value.code, actual.value.path) == (
                str(reference.value),
                reference.value.code,
                reference.value.path,
            )
        assert not cache_module._active_cache.get().entries
    assert len(compile_calls) == 3


def test_non_json_or_non_v3_config_bypasses_without_coercion(compile_calls):
    source = config()
    source["computations"] = tuple(source["computations"])
    legacy = {
        "version": "indicator_pack.v2",
        "features": [],
        "derivedFeatures": {"positive": "close > 1"},
    }
    with computation_plan_scope():
        for candidate in (source, legacy):
            assert compile_runtime_computation_plan(
                candidate
            ) is not compile_runtime_computation_plan(candidate)
        assert not cache_module._active_cache.get().entries
    assert len(compile_calls) == 4


def test_snapshot_probe_does_not_invoke_custom_equality():
    class CustomString(str):
        def __eq__(self, _other):
            raise AssertionError("Custom equality executed by cache eligibility")

    source = config()
    source["version"] = CustomString("indicator_pack.v3")
    assert cache_module._config_snapshot(source) is None
    source = config()
    source["computations"][0]["kind"] = CustomString("formula")
    assert cache_module._config_snapshot(source) is None
    source = config()
    source["loop"] = source
    assert cache_module._config_snapshot(source) is None


def test_nested_scopes_restore_parent_and_exception_closes_only_child():
    assert cache_module._active_cache.get() is None
    with computation_plan_scope():
        outer = cache_module._active_cache.get()
        first = compile_runtime_computation_plan(config())
        with pytest.raises(RuntimeError, match="stop"):
            with computation_plan_scope():
                inner = cache_module._active_cache.get()
                assert compile_runtime_computation_plan(config()) is not first
                raise RuntimeError("stop")
        assert inner.closed and not inner.entries and inner.bytes == inner.ast_nodes == 0
        assert cache_module._active_cache.get() is outer
        assert compile_runtime_computation_plan(config()) is first
    assert outer.closed and not outer.entries
    assert cache_module._active_cache.get() is None


def test_threads_and_nested_event_loop_inherit_same_attempt_cache():
    async def run():
        with computation_plan_scope():
            first = compile_runtime_computation_plan(config())

            async def nested():
                return compile_runtime_computation_plan(config())

            results = await asyncio.gather(
                *[asyncio.to_thread(lambda: asyncio.run(nested())) for _ in range(8)]
            )
            assert all(result is first for result in results)

    asyncio.run(run())


def test_concurrent_attempts_never_share_mutable_plans():
    async def run():
        ready = asyncio.Event()

        async def attempt():
            with computation_plan_scope():
                result = compile_runtime_computation_plan(config())
                await ready.wait()
                return result

        tasks = [asyncio.create_task(attempt()) for _ in range(2)]
        await asyncio.sleep(0)
        ready.set()
        first, second = await asyncio.gather(*tasks)
        assert first is not second
        assert first.computations[0].formula_tree is not second.computations[0].formula_tree

    asyncio.run(run())


def test_cancellation_closes_attempt_and_restores_outer_context():
    async def run():
        with computation_plan_scope():
            outer = cache_module._active_cache.get()
            opened = asyncio.Event()
            captured = []

            async def attempt():
                with computation_plan_scope():
                    captured.append(cache_module._active_cache.get())
                    compile_runtime_computation_plan(config())
                    opened.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(attempt())
            await opened.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert captured[0].closed and not captured[0].entries
            assert cache_module._active_cache.get() is outer

    asyncio.run(run())


def test_late_thread_compile_cannot_repopulate_closed_attempt(monkeypatch):
    started, release = Event(), Event()
    original = ComputationCompiler.compile

    def blocked(self, value):
        started.set()
        assert release.wait(5)
        return original(self, value)

    monkeypatch.setattr(ComputationCompiler, "compile", blocked)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with computation_plan_scope():
            cache = cache_module._active_cache.get()
            context = copy_context()
            future = executor.submit(context.run, compile_runtime_computation_plan, config())
            assert started.wait(5)
        assert cache.closed and not cache.entries
        release.set()
        assert future.result(timeout=5).computations[0].kind == "formula"
        assert cache.closed and not cache.entries and cache.bytes == cache.ast_nodes == 0


def test_lru_entry_limit_evicts_without_changing_returned_plan(monkeypatch):
    monkeypatch.setattr(cache_module, "_MAX_ENTRIES", 2)
    with computation_plan_scope():
        first = compile_runtime_computation_plan(config("input.close > 1"))
        second = compile_runtime_computation_plan(config("input.close > 2"))
        assert compile_runtime_computation_plan(config("input.close > 1")) is first
        compile_runtime_computation_plan(config("input.close > 3"))
        assert len(cache_module._active_cache.get().entries) == 2
        assert compile_runtime_computation_plan(config("input.close > 2")) is not second
        assert first.computations[0].formula_tree.body.comparators[0].value == 1


@pytest.mark.parametrize("limit", ["_MAX_KEY_BYTES", "_MAX_PLAN_AST_NODES", "_MAX_CACHE_BYTES"])
def test_oversized_keys_plans_and_owned_bytes_bypass(limit, monkeypatch, compile_calls):
    monkeypatch.setattr(cache_module, limit, 1)
    with computation_plan_scope():
        assert compile_runtime_computation_plan(config()) is not compile_runtime_computation_plan(
            config()
        )
        assert not cache_module._active_cache.get().entries
    assert len(compile_calls) == 2


@pytest.mark.parametrize("limit", ["_MAX_CACHE_BYTES", "_MAX_TOTAL_AST_NODES"])
def test_total_byte_and_ast_budgets_are_enforced(limit, monkeypatch):
    with computation_plan_scope():
        compile_runtime_computation_plan(config("input.close > 1"))
        cache = cache_module._active_cache.get()
        used = cache.bytes if limit == "_MAX_CACHE_BYTES" else cache.ast_nodes
        monkeypatch.setattr(cache_module, limit, used * 2 - 1)
        for value in range(2, 6):
            compile_runtime_computation_plan(config(f"input.close > {value}"))
            assert cache.bytes <= cache_module._MAX_CACHE_BYTES
            assert cache.ast_nodes <= cache_module._MAX_TOTAL_AST_NODES
            assert len(cache.entries) == 1


def test_config_snapshot_and_plan_cannot_disagree_during_catalogue_read(monkeypatch):
    source = config()
    original = feature_config_registry.get_computation_catalog

    def catalogue():
        source["computations"][0]["parameters"]["expression"] = "input.close > 9"
        return original()

    monkeypatch.setattr(feature_config_registry, "get_computation_catalog", catalogue)
    with computation_plan_scope():
        first = compile_runtime_computation_plan(source)
        assert first.computations[0].formula_tree.body.comparators[0].value == 1
        second = compile_runtime_computation_plan(source)
        assert second.computations[0].formula_tree.body.comparators[0].value == 9
        assert second is not first



def indicator_config(version="computation_transform.v1", *, mixed=False):
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
    items = []
    for name, length in (("ema", 5), ("sma", 3)):
        item = copy.deepcopy(INDICATOR_REGISTRY.resolve(name, "1.0.0").definition.default_instance())
        item["id"] = name
        item["parameters"]["length"] = length
        item["outputs"] = {"value": name}
        items.append(item)
    if mixed:
        items.extend(config()["computations"])
    if version == "computation_transform.v1":
        for item in items:
            for operand in item["inputs"].values():
                operand["ref"] = operand["ref"].replace("bar.", "source.")
    return {"version": version, "computations": items}


@pytest.mark.parametrize("version", ["computation_transform.v1", "indicator_pack.v3"])
@pytest.mark.parametrize("mixed", [False, True])
def test_indicator_transform_borrows_plan_not_market_or_checkpoint_state(version, mixed):
    from datetime import UTC, datetime, timedelta
    import math

    cfg = indicator_config(version, mixed=mixed)
    before = copy.deepcopy(cfg)
    reference = ComputationCompiler().compile(cfg)
    rows = [{"symbol": "TEST", "timeframe": "1m", "timestamp":
             (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=i)).isoformat(),
             "close": 100 + math.sin(i / 3), "is_closed": True} for i in range(40)]
    variables = {"symbol": "TEST", "timeframe": "1m", "__replayIntervalSeconds__": 60}
    expected_state, actual_state = {}, {}
    executor = ComputationExecutor()
    with computation_plan_scope():
        borrowed = compile_runtime_computation_plan(cfg)
        for row in rows:
            plan = compile_runtime_computation_plan(copy.deepcopy(cfg))
            assert plan is borrowed
            expected = executor.execute(reference, [row], variables=variables,
                                        node_config=cfg, replay_state=expected_state)
            actual = executor.execute(plan, [row], variables=variables,
                                      node_config=cfg, replay_state=actual_state)
            assert actual == expected
            assert actual_state == expected_state
        assert borrowed.fingerprint == reference.fingerprint
        # Interleaved streams must own separate indicators and source clocks.
        other = {}
        first = executor.execute(borrowed, rows[:1], variables=variables,
                                 node_config=cfg, replay_state=other)
        fresh = executor.execute(reference, rows[:1], variables=variables,
                                 node_config=cfg, replay_state={})
        assert first == fresh
        assert other != actual_state
    assert cfg == before


def test_indicator_config_nested_changes_invalidate_borrowed_plan():
    source = indicator_config()
    with computation_plan_scope():
        first = compile_runtime_computation_plan(source)
        source["computations"][0]["parameters"]["length"] = 8
        second = compile_runtime_computation_plan(source)
        assert second is not first and second.fingerprint != first.fingerprint
        source["computations"][0]["parameters"]["length"] = 5
        assert compile_runtime_computation_plan(source) is first
        source["computations"][0]["outputs"]["value"] = "renamed"
        assert compile_runtime_computation_plan(source) is not first


def test_native_catalog_hot_hits_do_not_rebuild_catalog(monkeypatch):
    # Count the expensive work without replacing the getter (custom getters
    # deliberately retain the dynamic catalogue fallback contract).
    calls = []
    original = feature_config_registry.json.dumps
    def counted(value, *args, **kwargs):
        if isinstance(value, dict) and value.get("schemaVersion") == "computation_catalog.v2":
            calls.append(1)
        return original(value, *args, **kwargs)
    monkeypatch.setattr(feature_config_registry.json, "dumps", counted)
    with computation_plan_scope():
        first = compile_runtime_computation_plan(indicator_config())
        initial = len(calls)
        for _ in range(100):
            assert compile_runtime_computation_plan(indicator_config()) is first
        assert len(calls) == initial
        assert initial <= 3
        assert cache_module._active_cache.get().catalog_observation is not None
    assert cache_module._active_cache.get() is None


def test_catalog_observation_is_single_bounded_and_cleared(monkeypatch):
    with computation_plan_scope():
        holder = cache_module._active_cache.get()
        compile_runtime_computation_plan(indicator_config())
        assert holder.catalog_observation is not None
    assert holder.catalog_observation is None
    monkeypatch.setattr(cache_module, "_MAX_KEY_BYTES", 1)
    with computation_plan_scope():
        holder = cache_module._active_cache.get()
        holder.catalog_fingerprint(feature_config_registry.get_computation_catalog)
        assert holder.catalog_observation is None


def test_indicator_custom_compiler_global_registry_cannot_borrow_native_catalog_token(monkeypatch):
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels.factory import CallableIndicatorKernel
    native = INDICATOR_REGISTRY.resolve("ema", "1.0.0")
    history = [5]
    custom = IndicatorRegistry()
    custom.register(CallableIndicatorKernel(native.definition, native._compute,
                    required_history=lambda parameters: history[0]))
    monkeypatch.setattr(compiler_module, "INDICATOR_REGISTRY", custom)
    cfg = indicator_config()
    cfg["computations"] = cfg["computations"][:1]
    compiler = ComputationCompiler(indicator_registry=custom)
    with computation_plan_scope():
        first = compile_runtime_computation_plan(cfg, compiler=compiler)
        history[0] = 100
        second = compile_runtime_computation_plan(cfg, compiler=compiler)
        public = compiler.compile(cfg)
        assert second is not first
        assert second.required_history == public.required_history
        assert first.required_history != second.required_history


def test_unsupported_indicator_error_compiles_only_once(monkeypatch, compile_calls):
    original = feature_config_registry.get_computation_catalog
    monkeypatch.setattr(feature_config_registry, "get_computation_catalog", lambda: original())
    cfg = indicator_config()
    cfg["computations"][0]["parameters"]["length"] = 0
    with computation_plan_scope():
        with pytest.raises(ComputationConfigError):
            compile_runtime_computation_plan(cfg)
    assert len(compile_calls) == 1


def test_custom_catalogue_cannot_change_captured_indicator_kind(monkeypatch):
    source = indicator_config()
    original = feature_config_registry.get_computation_catalog
    def catalogue():
        source["computations"] = config()["computations"]
        source["version"] = "indicator_pack.v3"
        return original()
    monkeypatch.setattr(feature_config_registry, "get_computation_catalog", catalogue)
    with computation_plan_scope():
        plan = compile_runtime_computation_plan(source)
        assert [item.kind for item in plan.computations] == ["indicator", "indicator"]
        assert not cache_module._active_cache.get().entries
