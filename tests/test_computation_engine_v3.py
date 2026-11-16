import asyncio
import inspect
from pathlib import Path

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import (
    INDICATOR_REGISTRY,
    IndicatorDefinition,
    IndicatorKernel,
    IndicatorRegistry,
    InputPortDefinition,
    OutputPortDefinition,
)
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_contracts import ComputationConfigError
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_migrations import migrate_indicator_pack_v2_to_v3
from ati_shared_sdk.common.workflow_runtime.feature_config_registry import get_computation_catalog, list_indicator_definitions
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def _bars(count: int = 30) -> list[dict[str, object]]:
    return [
        {
            "timestamp": f"2026-08-{1 + index // 24:02d}T{index % 24:02d}:00:00Z",
            "symbol": "TEST",
            "timeframe": "1h",
            "open": 100.0 + index,
            "high": 102.0 + index,
            "low": 99.0 + index,
            "close": 101.0 + index,
            "volume": 1000.0 + index * 10.0,
        }
        for index in range(count)
    ]


def test_computation_catalog_is_projected_from_all_executable_definitions() -> None:
    catalog = get_computation_catalog()

    assert catalog["schemaVersion"] == "computation_catalog.v2"
    assert len(catalog["items"]) == 50
    assert len(catalog["fingerprint"]) == 64
    assert len(INDICATOR_REGISTRY.definitions()) == 50
    assert {
        "rolling_mean", "rolling_stddev", "rolling_zscore", "rolling_median",
        "rolling_quantile", "rolling_percentile_rank", "session_time_quantile",
        "intraday_noise_area",
    } <= {item["name"] for item in catalog["items"]}
    for item in catalog["items"]:
        assert INDICATOR_REGISTRY.resolve(item["name"], item["version"])
        assert item["title"] and item["titleZh"]
        assert item["description"] and item["descriptionZh"]
        assert item["outputs"]
        assert item["requiredHistory"]["defaultBars"] >= 0
        assert item["availability"]["rowCardinality"] == "anchor"
        assert all(port["description"] and port["descriptionZh"] for port in item["inputs"])
        assert all(parameter["description"] and parameter["descriptionZh"] for parameter in item["parameters"])
        assert all(port["description"] and port["descriptionZh"] for port in item["outputs"])
        assert item["defaultInstance"]["condition"] == {"type": "always"}
        ComputationCompiler().compile({
            "version": "computation_transform.v1" if item.get("preferredNodeType") == "feature.computation_transform" else "indicator_pack.v3",
            "computations": [item["defaultInstance"]],
        })


@pytest.mark.parametrize('name', ['obv', 'pine_atr'])
def test_preferred_transform_catalog_default_does_not_mutate_raw_indicator_defaults(name):
    from copy import deepcopy
    definition = INDICATOR_REGISTRY.resolve(name, '1.0.0').definition
    original = deepcopy(definition.default_instance())
    item = next(row for row in get_computation_catalog()['items'] if row['name'] == name)
    assert item['preferredNodeType'] == 'feature.computation_transform'
    assert all(value['ref'].startswith('source.') for value in item['defaultInstance']['inputs'].values())
    assert definition.default_instance() == original
    ComputationCompiler().compile({'version': 'indicator_pack.v3', 'computations': [original]})
    with pytest.raises(ComputationConfigError, match='must use source'):
        ComputationCompiler().compile({'version': 'computation_transform.v1', 'computations': [original]})


@pytest.mark.parametrize('node_type,version', [('feature.indicator_pack', 'indicator_pack.v3'),
                                             ('feature.computation_transform', 'computation_transform.v1')])
def test_explicit_node_catalog_defaults_compile_without_relaxing_port_restrictions(node_type, version):
    catalog = get_computation_catalog(node_type=node_type)
    assert catalog['defaultNodeType'] == node_type
    assert catalog['items']
    for item in catalog['items']:
        assert item['defaultInstance'] == item['defaultInstancesByNodeType'][node_type]
        ComputationCompiler().compile({'version': version, 'computations': [item['defaultInstance']]})


def test_explicit_v2_migration_materializes_typed_v3_inputs_without_mutating_source() -> None:
    source = {
        "version": "indicator_pack.v2",
        "features": [
            {"type": "ema", "inputs": {"source": "close"}, "params": {"length": 3}, "outputs": ["ema3"]},
        ],
        "derivedFeatures": {"aboveTrend": "close > ema3"},
    }

    migrated = migrate_indicator_pack_v2_to_v3(source)

    assert source["version"] == "indicator_pack.v2"
    assert migrated["version"] == "indicator_pack.v3"
    assert migrated["computations"][1]["inputs"] == {
        "ema3": {"type": "series", "ref": "feature.ema3"},
    }
    assert migrated["computations"][1]["parameters"]["expression"] == "bar.close > input.ema3"
    assert all("legacyAdapter" not in item and "legacyFormula" not in item for item in migrated["computations"])
    assert ComputationCompiler().compile(migrated).source_version == "indicator_pack.v3"


def test_formula_boolean_outputs_remain_typed_when_reused_by_later_formulas() -> None:
    config = {
        "version": "indicator_pack.v2",
        "features": [],
        "derivedFeatures": {
            "insideRange": "close >= low and close <= high",
            "confirmed": "insideRange and volume > 0",
        },
    }

    plan = ComputationCompiler().compile(config)
    result = ComputationExecutor().execute(plan, _bars(3), variables={}, node_config=config)

    assert result.feature_rows[-1]["insideRange"] is True
    assert result.feature_rows[-1]["confirmed"] is True


def test_v3_formula_counts_typed_boolean_outputs_without_implicit_coercion() -> None:
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "price_up",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {},
                "parameters": {
                    "expression": "bar.close > bar.open",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "priceUp"},
            },
            {
                "id": "has_volume",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {},
                "parameters": {
                    "expression": "bar.volume > 0",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "hasVolume"},
            },
            {
                "id": "match_count",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {
                    "priceUp": {"type": "series", "ref": "feature.priceUp"},
                    "hasVolume": {"type": "series", "ref": "feature.hasVolume"},
                },
                "parameters": {
                    "expression": "count_true(input.priceUp, input.hasVolume, False)",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "matchCount"},
            },
        ],
    }

    plan = ComputationCompiler().compile(config)
    result = ComputationExecutor().execute(plan, _bars(3), variables={}, node_config=config)

    assert [row["matchCount"] for row in result.feature_rows] == [2, 2, 2]


def test_v3_formula_preserves_raw_time_as_string_for_session_comparisons() -> None:
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "valid_session",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {"time": {"type": "series", "ref": "bar.time"}},
                "parameters": {
                    "expression": (
                        "(input.time >= '09:40' and input.time <= '11:30') or "
                        "(input.time >= '13:30' and input.time <= '15:45')"
                    ),
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "validTradingSession"},
            }
        ],
    }
    bars = [
        {**bar, "timestamp": timestamp}
        for bar, timestamp in zip(
            _bars(3),
            (
                "2026-08-03T14:15:00Z",
                "2026-08-03T16:15:00Z",
                "2026-08-03T18:00:00Z",
            ),
            strict=True,
        )
    ]

    plan = ComputationCompiler().compile(config)
    result = ComputationExecutor().execute(plan, bars, variables={}, node_config=config)

    assert [row["validTradingSession"] for row in result.feature_rows] == [
        True,
        False,
        True,
    ]


def test_computation_transform_preserves_boolean_types_from_external_feature_rows() -> None:
    config = {
        "version": "computation_transform.v1",
        "computations": [
            {
                "id": "hard_entry_conditions",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {
                    "isSecondPullback": {"type": "series", "ref": "source.isSecondPullback"},
                    "retracement2": {"type": "series", "ref": "source.retracement2"},
                    "pullback2NoCloseBelowVwap": {
                        "type": "series",
                        "ref": "source.pullback2NoCloseBelowVwap",
                    },
                    "reboundCandle": {"type": "series", "ref": "source.reboundCandle"},
                },
                "parameters": {
                    "expression": (
                        "input.isSecondPullback and input.retracement2 < 0.50 and "
                        "input.pullback2NoCloseBelowVwap and input.reboundCandle"
                    ),
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "hardConditions"},
            }
        ],
    }
    rows = [
        {
            "symbol": "SPY",
            "timestamp": "2026-09-11T14:30:00Z",
            "isSecondPullback": True,
            "retracement2": 0.25,
            "pullback2NoCloseBelowVwap": True,
            "reboundCandle": True,
        },
        {
            "symbol": "SPY",
            "timestamp": "2026-09-11T14:35:00Z",
            "isSecondPullback": True,
            "retracement2": 0.60,
            "pullback2NoCloseBelowVwap": True,
            "reboundCandle": True,
        },
    ]

    plan = ComputationCompiler().compile(config)
    result = ComputationExecutor().execute(plan, rows, variables={}, node_config=config)

    assert [row["hardConditions"] for row in result.feature_rows] == [True, False]


def test_v3_formula_rejects_string_time_passthrough_with_generation_error_path() -> None:
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "bar_time_value",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {"time": {"type": "series", "ref": "bar.time"}},
                "parameters": {
                    "expression": "input.time",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "barTime"},
            }
        ],
    }

    with pytest.raises(ComputationConfigError) as error:
        ComputationCompiler().compile(config)

    assert error.value.code == "formula_parse_invalid"
    assert error.value.path == "computations[0].parameters.expression"
    assert "Formula output type is inconsistent" in str(error.value)


def test_every_catalog_default_executes_through_the_same_generic_node_executor() -> None:
    engine = StrategyStudioWorkflowEngine()
    for item in get_computation_catalog()["items"]:
        transform = item.get('preferredNodeType') == 'feature.computation_transform'
        if transform:
            from datetime import datetime, timedelta
            if 'frameBindingsByNodeType' in item:
                # Causal components need prior typed producer output, including
                # genuine missing volume. Do not fabricate its missing evidence.
                from test_source_oracle import inputs, pipeline
                feature_rows, _ = pipeline(inputs(30))
            else:
                # Raw OHLCV reducers require finite volume and explicit clocks;
                # the component oracle intentionally contains missing volume.
                feature_rows = _bars(30)
            for row in feature_rows:
                for alias in item['defaultInstance']['outputs'].values():
                    row.pop(alias, None)
                start = datetime.fromisoformat(row['timestamp'])
                row.update(start=start.isoformat(), end=(start+timedelta(minutes=5)).isoformat(),
                           periodIdentity='SYNTHETIC_TEST_PERIOD', referenceValue=row['close'], levelEvents=[])
            payload = {'type':'feature_set','data':{'featureRows':feature_rows,'latest':feature_rows[-1],'rows':30},'artifacts':{'bars':feature_rows}}
            resolved = {'features':payload}
        else:
            resolved = {'bars':_bars(30)}
        run = asyncio.run(engine.debug_node(
            node_type='feature.computation_transform' if transform else 'feature.indicator_pack',
            config={'version':'computation_transform.v1' if transform else 'indicator_pack.v3', 'computations':[item['defaultInstance']]},
            resolved_inputs=resolved,
        ))
        assert run.status == "completed", f"{item['name']}: {run.error}"
        assert len(run.output["data"]["featureRows"]) == 30


def test_indicator_pack_v3_feature_rows_are_identical_across_runtime_modes() -> None:
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "ema_fast",
                "kind": "indicator",
                "implementation": {"name": "ema", "version": "1.0.0"},
                "inputs": {"source": {"type": "series", "ref": "bar.close"}},
                "parameters": {"length": 3},
                "condition": {"type": "always"},
                "outputs": {"value": "emaFast"},
            },
            {
                "id": "above_ema",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {"ema": {"type": "series", "ref": "feature.emaFast"}},
                "parameters": {
                    "expression": "bar.close > input.ema",
                    "language": "feature_formula.v2",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "aboveEma"},
            },
        ],
    }
    engine = StrategyStudioWorkflowEngine()
    outputs = {}
    runtime_cases = {
        "research": ("research", {}),
        "backtest": ("backtest", {}),
        "simulation": ("backtest", {"runtimeMode": "simulation"}),
        "paper": ("paper", {}),
        "live": ("live", {}),
        "replay": ("replay", {}),
    }
    for environment, (runtime_mode, variables) in runtime_cases.items():
        run = asyncio.run(
            engine.debug_node(
                node_type="feature.indicator_pack",
                config=config,
                resolved_inputs={"bars": _bars(12)},
                runtime_mode=runtime_mode,
                variables=variables,
            )
        )
        assert run.status == "completed", f"{environment}: {run.error}"
        outputs[environment] = run.output["data"]["featureRows"]

    baseline = outputs["research"]
    assert all(rows == baseline for rows in outputs.values())


def test_all_24_legacy_registry_items_have_v2_to_v3_output_parity() -> None:
    catalog_by_name = {item["name"]: item for item in get_computation_catalog()["items"] if item["version"] == "1.0.0"}
    bars = _bars(30)
    engine = StrategyStudioWorkflowEngine()
    legacy_definitions = list_indicator_definitions()
    assert len(legacy_definitions) == 24

    for legacy_definition in legacy_definitions:
        name = legacy_definition["name"]
        legacy_instance = dict(legacy_definition["defaultConfig"])
        if name == "lorentzian_classification":
            legacy_instance["inputs"] = {"featureRefs": ["close"]}
        legacy_run = asyncio.run(engine.debug_node(
            node_type="feature.indicator_pack",
            config={"version": "indicator_pack.v2", "features": [legacy_instance]},
            resolved_inputs={"bars": bars},
        ))
        v3_run = asyncio.run(engine.debug_node(
            node_type="feature.indicator_pack",
            config={"version": "indicator_pack.v3", "computations": [catalog_by_name[name]["defaultInstance"]]},
            resolved_inputs={"bars": bars},
        ))
        assert legacy_run.status == "completed", f"{name}: {legacy_run.error}"
        assert v3_run.status == "completed", f"{name}: {v3_run.error}"
        aliases = list(catalog_by_name[name]["defaultInstance"]["outputs"].values())
        assert [
            {alias: row.get(alias) for alias in aliases}
            for row in legacy_run.output["data"]["featureRows"]
        ] == [
            {alias: row.get(alias) for alias in aliases}
            for row in v3_run.output["data"]["featureRows"]
        ], name


def test_indicator_pack_v3_executes_indicator_formula_and_output_condition() -> None:
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "ema_fast",
                "kind": "indicator",
                "implementation": {"name": "ema", "version": "1.0.0"},
                "inputs": {"source": {"type": "series", "ref": "bar.close"}},
                "parameters": {"length": 3},
                "condition": {"type": "always"},
                "outputs": {"value": "emaFast"},
            },
            {
                "id": "ema_gap",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {
                    "fast": {"type": "series", "ref": "feature.emaFast"},
                    "close": {"type": "series", "ref": "bar.close"},
                },
                "parameters": {
                    "expression": "input.close - input.fast",
                    "language": "feature_formula.v2",
                },
                "condition": {
                    "type": "expression",
                    "language": "feature_formula.v2",
                    "expression": "bar.volume > 1010",
                    "onFalse": "null",
                    "onNull": "false",
                },
                "outputs": {"value": "emaGap"},
            },
        ],
    }

    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack",
            config=config,
            resolved_inputs={"bars": _bars(6)},
        )
    )

    assert run.status == "completed", run.error
    rows = run.output["data"]["featureRows"]
    assert rows[0]["emaFast"] is not None
    assert rows[0]["emaGap"] is None
    assert rows[1]["emaGap"] is None
    assert rows[2]["emaGap"] is not None
    assert len(rows) == 6
    assert all(row["eventTime"] == row["timestamp"] for row in rows)


def test_compiler_builds_dependency_order_independent_of_canvas_order() -> None:
    plan = ComputationCompiler().compile(
        {
            "version": "indicator_pack.v3",
            "computations": [
                {
                    "id": "ema_slow",
                    "kind": "indicator",
                    "implementation": {"name": "ema", "version": "1.0.0"},
                    "inputs": {"source": {"type": "series", "ref": "feature.emaFast"}},
                    "parameters": {"length": 5},
                    "condition": {"type": "always"},
                    "outputs": {"value": "emaSlow"},
                },
                {
                    "id": "ema_fast",
                    "kind": "indicator",
                    "implementation": {"name": "ema", "version": "1.0.0"},
                    "inputs": {"source": {"type": "series", "ref": "bar.close"}},
                    "parameters": {"length": 3},
                    "condition": {"type": "always"},
                    "outputs": {"value": "emaFast"},
                },
            ],
        }
    )

    assert [item.computation_id for item in plan.computations] == ["ema_fast", "ema_slow"]
    assert plan.required_history.bar_warmup == 8
    assert plan.required_history.calendar_windows == ()
    assert len(plan.fingerprint) == 64
    assert len(plan.catalog_fingerprint) == 64


def test_workflow_engine_contains_no_indicator_dispatch_and_formula_runtime_uses_no_eval() -> None:
    execute_source = inspect.getsource(StrategyStudioWorkflowEngine._execute_indicator_pack)
    lookback_source = inspect.getsource(StrategyStudioWorkflowEngine._required_lookback_for_node)
    formula_source = Path(__file__).parents[1].joinpath(
        "src/ati_shared_sdk/common/workflow_runtime/formula_feature_engine.py"
    ).read_text(encoding="utf-8")

    assert "feature_type" not in execute_source
    assert "feature_type" not in lookback_source
    assert "INDICATOR_REGISTRY" not in execute_source
    assert "eval(" not in formula_source
    assert "function_name ==" not in formula_source
    assert "_FORMULA_FUNCTION_RUNTIMES[function_name]" in formula_source
    assert "strategy_semantics.indicators import" not in Path(__file__).parents[1].joinpath(
        "src/ati_shared_sdk/common/workflow_runtime/workflow_engine.py"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("mutator", "code"),
    [
        (lambda config: config["computations"][0]["implementation"].update(version="latest"), "indicator_implementation_unknown"),
        (lambda config: config["computations"][0]["outputs"].update(value="close"), "feature_kernel_output_conflict"),
    ],
)
def test_compiler_rejects_unversioned_implementation_and_reserved_output(mutator, code: str) -> None:
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "ema_fast",
                "kind": "indicator",
                "implementation": {"name": "ema", "version": "1.0.0"},
                "inputs": {"source": {"type": "series", "ref": "bar.close"}},
                "parameters": {"length": 3},
                "condition": {"type": "always"},
                "outputs": {"value": "emaFast"},
            }
        ],
    }
    mutator(config)

    with pytest.raises(ComputationConfigError) as error:
        ComputationCompiler().compile(config)

    assert error.value.code == code


@pytest.mark.parametrize(
    ("path", "mutator"),
    [
        ("computations[0].mystery", lambda item: item.update(mystery=True)),
        ("computations[0].implementation.module", lambda item: item["implementation"].update(module="unsafe")),
        ("computations[0].inputs.source.path", lambda item: item["inputs"]["source"].update(path="close")),
        ("computations[0].condition.extra", lambda item: item["condition"].update(extra=True)),
    ],
)
def test_v3_contract_is_closed_at_every_executable_boundary(path: str, mutator) -> None:
    item = {
        "id": "ema_fast",
        "kind": "indicator",
        "implementation": {"name": "ema", "version": "1.0.0"},
        "inputs": {"source": {"type": "series", "ref": "bar.close"}},
        "parameters": {"length": 3},
        "condition": {"type": "always"},
        "outputs": {"value": "emaFast"},
    }
    mutator(item)

    with pytest.raises(ComputationConfigError) as error:
        ComputationCompiler().compile({"version": "indicator_pack.v3", "computations": [item]})

    assert error.value.code == "computation_config_invalid"
    assert error.value.path == path


def test_new_kernel_runs_by_registry_mapping_without_engine_dispatch_changes() -> None:
    class DoubleKernel(IndicatorKernel):
        definition = IndicatorDefinition(
            name="test_double",
            version="1.0.0",
            title="Test Double",
            title_zh="测试双倍",
            description="Double an input series.",
            description_zh="将输入序列加倍。",
            category="test",
            input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
            parameters=(),
            output_ports=(OutputPortDefinition("value", default_alias="doubled"),),
        )

        def compute(self, context, inputs, parameters):
            return {"value": [None if value is None else float(value) * 2 for value in inputs["source"]]}

    registry = IndicatorRegistry()
    kernel = DoubleKernel()
    registry.register(kernel)
    with pytest.raises(ValueError, match="Duplicate indicator implementation"):
        registry.register(kernel)
    plan = ComputationCompiler(indicator_registry=registry).compile({
        "version": "indicator_pack.v3",
        "computations": [kernel.definition.default_instance()],
    })

    result = ComputationExecutor().execute(plan, _bars(3), variables={}, node_config={})

    assert [row["doubled"] for row in result.feature_rows] == [202.0, 204.0, 206.0]



@pytest.mark.parametrize('tag', ['series<number>', 'series<boolean>', 'series<string>'])
def test_annotated_single_series_decodes_without_rewriting_config_or_coercing_values(tag):
    from copy import deepcopy
    config = {'version': 'computation_transform.v1', 'computations': [{
        'id': 'echo', 'kind': 'formula',
        'implementation': {'name': 'feature_formula', 'version': '2.0.0'},
        'inputs': {'value': {'type': tag, 'ref': 'source.close'}},
        'parameters': {'expression': 'input.value', 'language': 'feature_formula.v2'},
        'condition': {'type': 'always'}, 'outputs': {'value': 'echoValue'}}]}
    original = deepcopy(config)
    plain = deepcopy(config)
    plain['computations'][0]['inputs']['value']['type'] = 'series'
    compiler = ComputationCompiler()
    annotated_plan, plain_plan = compiler.compile(config), compiler.compile(plain)
    from dataclasses import replace
    import ast
    left, right = annotated_plan.computations[0], plain_plan.computations[0]
    assert replace(left, formula_tree=None) == replace(right, formula_tree=None)
    assert ast.dump(left.formula_tree) == ast.dump(right.formula_tree)
    assert annotated_plan.canonical_config == original and config == original
    executor = ComputationExecutor()
    assert executor.execute(annotated_plan, _bars(3), variables={}, node_config=config).feature_rows == executor.execute(plain_plan, _bars(3), variables={}, node_config=plain).feature_rows


@pytest.mark.parametrize('tag', ['series<object>', 'series<float>', 'number', 'bar', 'Series<number>'])
def test_unknown_annotated_reference_types_still_fail(tag):
    compiler = ComputationCompiler()
    with pytest.raises(ComputationConfigError) as error:
        compiler._parse_reference({'type': tag, 'ref': 'source.close'}, path='inputs.value',
            computation_id='fixture', source_version='computation_transform.v1')
    assert error.value.code == 'computation_input_type_mismatch'
