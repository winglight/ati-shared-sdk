"""Attempt-owned planning must not expose or retain mutable machine programs."""

import ast
import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event

import pytest

from ati_shared_sdk.common.strategy_semantics import state_machine, window_dsl
from ati_shared_sdk.common.workflow_runtime import computation_runtime_cache as cache_module
from ati_shared_sdk.common.workflow_runtime import feature_config_registry
from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import (
    compile_runtime_computation_plan,
    compile_runtime_state_machine_program,
    computation_plan_scope,
)


def config(expression="close > 1"):
    return {
        "version": "feature_state_machine.v1",
        "windows": {"positive": expression},
        "machines": [
            {
                "id": "m",
                "initialState": "IDLE",
                "variables": {"counter": 0},
                "transitions": [
                    {
                        "id": "enter",
                        "from": ["IDLE"],
                        "to": "ACTIVE",
                        "when": "positive",
                        "set": {"counter": "1"},
                    }
                ],
            }
        ],
        "exports": {"value": "positive"},
    }


@pytest.fixture
def compile_calls(monkeypatch):
    calls = []
    original = state_machine.compile_state_machine_config

    def observed(value, *, available_features=None):
        calls.append((value, available_features))
        return original(value, available_features=available_features)

    monkeypatch.setattr(state_machine, "compile_state_machine_config", observed)
    return calls


def test_planning_hits_but_public_ast_and_config_stay_independent(compile_calls):
    source = config()
    with computation_plan_scope():
        first = compile_runtime_state_machine_program(source)
        for _ in range(3):
            assert compile_runtime_state_machine_program(copy.deepcopy(source)) is first
            feature_config_registry.validate_node_config_template("feature.state_machine", source)
        assert len(compile_calls) == 1
        public = state_machine.compile_state_machine_config(source)
        original = ast.dump(first.windows.outputs["positive"].tree, include_attributes=True)
        public.windows.outputs["positive"].tree.body.comparators[0].value = 999
        public.machines[0].variables["counter"] = 999
        public.config["windows"]["positive"] = "False"
        assert ast.dump(first.windows.outputs["positive"].tree, include_attributes=True) == original
        assert first.machines[0].variables["counter"] == 0
        assert first.config["windows"]["positive"] == "close > 1"
        assert compile_runtime_state_machine_program(config()) is first
    with computation_plan_scope():
        other = compile_runtime_state_machine_program(config())
        assert (
            other is not first
            and other.windows.outputs["positive"].tree is not first.windows.outputs["positive"].tree
        )
    assert compile_runtime_state_machine_program(config()) is not first


def test_available_features_none_empty_sequence_order_and_set_semantics(compile_calls):
    with computation_plan_scope():
        unrestricted = compile_runtime_state_machine_program(config())
        for features in ([], (), set(), frozenset()):
            with pytest.raises(state_machine.StateMachineError) as error:
                compile_runtime_state_machine_program(config(), available_features=features)
            assert error.value.code == "state_machine_expression_reference_unknown"
        assert compile_runtime_state_machine_program(config()) is unrestricted
        plans = [
            compile_runtime_state_machine_program(config(), available_features=features)
            for features in (
                ["close", "volume"],
                ["volume", "close"],
                ("close", "volume"),
                {"close", "volume"},
                frozenset({"close", "volume"}),
            )
        ]
        assert len({id(plan) for plan in plans}) == 5
        assert (
            compile_runtime_state_machine_program(
                config(), available_features=set(["volume", "close"])
            )
            is plans[3]
        )
        assert (
            compile_runtime_state_machine_program(config(), available_features=["close", "volume"])
            is plans[0]
        )


@pytest.mark.parametrize(
    "target,attribute",
    [
        (state_machine, "WINDOW_DSL_VERSION"),
        (window_dsl, "WINDOW_DSL_VERSION"),
    ],
)
def test_window_language_changes_invalidate(target, attribute, monkeypatch):
    with computation_plan_scope():
        first = compile_runtime_state_machine_program(config())
        monkeypatch.setattr(target, attribute, "changed-window-language")
        second = compile_runtime_state_machine_program(config())
        assert first is not second


def test_config_version_and_implementation_changes_invalidate(monkeypatch):
    with computation_plan_scope():
        first = compile_runtime_state_machine_program(config())
        second = compile_runtime_state_machine_program(config("close > 2"))
        assert second is not first and second.config_hash != first.config_hash
        original = state_machine.compile_state_machine_config
        monkeypatch.setattr(
            state_machine, "compile_state_machine_config", lambda *a, **kw: original(*a, **kw)
        )
        assert compile_runtime_state_machine_program(config()) is not first
        monkeypatch.setattr(state_machine, "STATE_MACHINE_VERSION", "unsupported-next-version")
        with pytest.raises(
            state_machine.StateMachineError, match="Unsupported state-machine version"
        ):
            compile_runtime_state_machine_program(config())


def test_errors_and_custom_inputs_are_never_cached(compile_calls):
    with computation_plan_scope():
        for _ in range(2):
            with pytest.raises(state_machine.StateMachineError):
                compile_runtime_state_machine_program(config(), available_features=[])
        assert not cache_module._active_cache.get().entries
        custom_config = type("Config", (dict,), {})(config())
        assert compile_runtime_state_machine_program(
            custom_config
        ) is not compile_runtime_state_machine_program(custom_config)
        features = type("Features", (list,), {})(["close"])
        assert compile_runtime_state_machine_program(
            config(), available_features=features
        ) is not compile_runtime_state_machine_program(config(), available_features=features)
        assert not cache_module._active_cache.get().entries
    assert len(compile_calls) == 6


def test_cancelled_scope_closes_machine_plans_and_restores_parent():
    async def run():
        started = asyncio.Event()
        captured = []
        with computation_plan_scope():
            parent = cache_module._active_cache.get()
            parent_plan = compile_runtime_state_machine_program(config())

            async def attempt():
                with computation_plan_scope():
                    captured.append(cache_module._active_cache.get())
                    assert compile_runtime_state_machine_program(config()) is not parent_plan
                    started.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(attempt())
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert captured[0].closed and not captured[0].entries
            assert cache_module._active_cache.get() is parent
            assert compile_runtime_state_machine_program(config()) is parent_plan
            assert (
                await asyncio.to_thread(compile_runtime_state_machine_program, config())
                is parent_plan
            )
        assert parent.closed and parent.bytes == parent.ast_nodes == 0

    asyncio.run(run())


def test_machine_late_thread_cannot_repopulate_closed_scope(monkeypatch):
    started, release = Event(), Event()
    original = state_machine.compile_state_machine_config

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(state_machine, "compile_state_machine_config", blocked)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with computation_plan_scope():
            cache = cache_module._active_cache.get()
            future = executor.submit(
                copy_context().run, compile_runtime_state_machine_program, config()
            )
            assert started.wait(5)
        release.set()
        assert future.result(timeout=5).config_hash
        assert cache.closed and not cache.entries and cache.bytes == cache.ast_nodes == 0


@pytest.mark.parametrize("limit", ["_MAX_KEY_BYTES", "_MAX_PLAN_AST_NODES", "_MAX_CACHE_BYTES"])
def test_oversized_machine_entries_bypass(limit, monkeypatch):
    monkeypatch.setattr(cache_module, limit, 1)
    with computation_plan_scope():
        assert compile_runtime_state_machine_program(
            config()
        ) is not compile_runtime_state_machine_program(config())
        assert not cache_module._active_cache.get().entries


@pytest.mark.parametrize("limit", ["_MAX_ENTRIES", "_MAX_CACHE_BYTES", "_MAX_TOTAL_AST_NODES"])
def test_formula_and_machine_share_one_capacity_budget(limit, monkeypatch):
    formula = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "a",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "parameters": {"language": "feature_formula.v2", "expression": "1"},
                "inputs": {},
                "outputs": {"value": "a"},
                "condition": {"type": "always"},
            }
        ],
    }
    with computation_plan_scope():
        compile_runtime_state_machine_program(config())
        cache = cache_module._active_cache.get()
        used = {
            "_MAX_ENTRIES": len(cache.entries),
            "_MAX_CACHE_BYTES": cache.bytes,
            "_MAX_TOTAL_AST_NODES": cache.ast_nodes,
        }[limit]
        monkeypatch.setattr(cache_module, limit, used)
        compile_runtime_computation_plan(formula)
        assert len(cache.entries) == 1
        assert cache.bytes <= cache_module._MAX_CACHE_BYTES
        assert cache.ast_nodes <= cache_module._MAX_TOTAL_AST_NODES


def test_snapshot_detaches_source_mutation_during_environment_read(monkeypatch):
    source = config()
    original = cache_module._state_machine_environment_key

    def environment():
        source["windows"]["positive"] = "close > 999"
        return original()

    monkeypatch.setattr(cache_module, "_state_machine_environment_key", environment)
    with computation_plan_scope():
        first = compile_runtime_state_machine_program(source)
        assert first.config["windows"]["positive"] == "close > 1"
        assert (
            compile_runtime_state_machine_program(source).config["windows"]["positive"]
            == "close > 999"
        )
