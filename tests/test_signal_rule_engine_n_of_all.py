from __future__ import annotations

import pytest

from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import (
    DSL_V3_VERSION,
    DSL_VERSION,
    SignalRuleEngineDslError,
    compile_signal_rule_engine_config,
    evaluate_signal_rule_engine_feature_sets_vectorized,
    evaluate_signal_rule_engine_vectorized,
)


def _rule(rule_id: str, ref: str, **extra: object) -> dict[str, object]:
    return {
        "id": rule_id,
        "left": {"type": "feature", "ref": ref},
        "operator": "is_true",
        **extra,
    }


def _bars(count: int) -> list[dict[str, object]]:
    return [
        {
            "timestamp": f"2026-08-01T00:0{index}:00+00:00",
            "symbol": "MNQ",
            "timeframe": "1m",
            "close": 100 + index,
        }
        for index in range(count)
    ]


def test_n_of_all_ignores_optional_rules_and_requires_must_rules() -> None:
    bars = _bars(3)
    rows = [
        {**bars[0], "a": True, "b": True, "c": False},
        {**bars[1], "a": False, "b": True, "c": True},
        {**bars[2], "a": True, "b": False, "c": True},
    ]
    config = {
        "version": DSL_VERSION,
        "direction": "long_only",
        "combine": "n_of_all",
        "minimumMatches": 2,
        "must": ["b"],
        "entryRules": [
            _rule("a", "a", required=False),
            _rule("b", "b"),
            _rule("c", "c"),
        ],
        "exitRules": [],
    }

    result = evaluate_signal_rule_engine_vectorized(
        bars,
        rows,
        config,
        symbol="MNQ",
        timeframe="1m",
    )

    assert [signal["barIndex"] for signal in result.signals] == [1]
    assert result.signals[0]["matchedRuleIds"] == ["b", "c"]
    assert result.rule_traces["combine"] == "n_of_all"
    assert result.rule_traces["minimumMatches"] == 2
    assert result.rule_traces["must"] == ["b"]


def test_optional_only_group_is_neutral_true() -> None:
    bars = _bars(2)
    rows = [
        {**bars[0], "optional": False},
        {**bars[1], "optional": True},
    ]
    result = evaluate_signal_rule_engine_vectorized(
        bars,
        rows,
        {
            "version": DSL_VERSION,
            "direction": "long_only",
            "combine": "all",
            "entryRules": [_rule("optional", "optional", required=False)],
            "exitRules": [],
        },
        symbol="MNQ",
        timeframe="1m",
    )

    assert [signal["barIndex"] for signal in result.signals] == [0, 1]
    assert result.signals[0]["failedOptionalRuleIds"] == ["optional"]


def test_v3_flattens_multiple_inputs_into_one_rule_group() -> None:
    bars = _bars(2)
    config = {
        "version": DSL_V3_VERSION,
        "direction": "long_only",
        "anchorInput": "base",
        "alignment": {"mode": "exact", "onMissing": "unknown"},
        "unknownPolicy": "no_signal",
        "featureSets": [{
            "inputAlias": "base",
            "inputAliases": ["base", "context", "lifecycle"],
            "entryCombine": "all",
            "entryRules": [
                _rule("optional_window", "window", required=False),
                _rule("balanced", "balanced"),
                _rule("trigger", "trigger"),
            ],
            "exitCombine": "any",
            "exitRules": [],
        }],
        "featureSetCombine": {"entry": "all", "exit": "any"},
    }
    result = evaluate_signal_rule_engine_feature_sets_vectorized(
        {
            "base": [{**bars[0], "window": False}, {**bars[1], "window": True}],
            "context": [{**bars[0], "balanced": True}, {**bars[1], "balanced": False}],
            "lifecycle": [{**bars[0], "trigger": True}, {**bars[1], "trigger": True}],
        },
        bars,
        config,
        symbol="MNQ",
        timeframe="1m",
    )

    assert [(signal["barIndex"], signal["action"]) for signal in result.signals] == [(0, "BUY")]


@pytest.mark.parametrize(
    ("patch", "code", "path"),
    [
        ({"combine": "n_of_all"}, "signal_rule_dsl_invalid_minimum_matches", "config.minimumMatches"),
        ({"combine": "n_of_all", "minimumMatches": 4}, "signal_rule_dsl_invalid_minimum_matches", "config.minimumMatches"),
        ({"combine": "n_of_all", "minimumMatches": 1, "must": ["missing"]}, "signal_rule_dsl_invalid_must", "config.must"),
        ({"combine": "all", "minimumMatches": 1}, "signal_rule_dsl_match_policy_field_forbidden", "config.minimumMatches"),
        ({"combine": "any", "must": []}, "signal_rule_dsl_match_policy_field_forbidden", "config.must"),
    ],
)
def test_n_of_all_rejects_ambiguous_or_inert_config(
    patch: dict[str, object],
    code: str,
    path: str,
) -> None:
    config = {
        "version": DSL_VERSION,
        "direction": "long_only",
        "combine": "all",
        "entryRules": [_rule("a", "a"), _rule("b", "b"), _rule("c", "c")],
        "exitRules": [],
        **patch,
    }

    with pytest.raises(SignalRuleEngineDslError) as error:
        compile_signal_rule_engine_config(config, available_features={"a", "b", "c"})

    assert error.value.code == code
    assert error.value.path == path


def test_v3_feature_set_n_of_all_uses_the_same_threshold_and_must_semantics() -> None:
    bars = _bars(2)
    entry_rows = [
        {**bars[0], "a": True, "b": True, "c": False},
        {**bars[1], "a": False, "b": True, "c": True},
    ]
    config = {
        "version": DSL_V3_VERSION,
        "direction": "long_only",
        "anchorInput": "entry",
        "alignment": {"mode": "exact", "onMissing": "unknown"},
        "unknownPolicy": "no_signal",
        "featureSets": [
            {
                "inputAlias": "entry",
                "entryCombine": "n_of_all",
                "entryMinimumMatches": 2,
                "entryMust": ["a"],
                "entryRules": [_rule("a", "a"), _rule("b", "b"), _rule("c", "c")],
                "exitCombine": "any",
                "exitRules": [],
            }
        ],
        "featureSetCombine": {"entry": "all", "exit": "any"},
    }

    result = evaluate_signal_rule_engine_feature_sets_vectorized(
        {"entry": entry_rows},
        bars,
        config,
        symbol="MNQ",
        timeframe="1m",
    )

    assert [signal["barIndex"] for signal in result.signals] == [0]


def test_v3_all_ignores_feature_set_groups_without_rules_for_the_current_side() -> None:
    bars = _bars(2)
    shared_rows = [
        {**bars[0], "sharedReady": True},
        {**bars[1], "sharedReady": True},
    ]
    long_rows = [
        {**bars[0], "longReady": True},
        {**bars[1], "longReady": False},
    ]
    short_rows = [
        {**bars[0], "shortReady": False},
        {**bars[1], "shortReady": True},
    ]
    config = {
        "version": DSL_V3_VERSION,
        "direction": "long_short",
        "anchorInput": "shared",
        "alignment": {"mode": "exact", "onMissing": "unknown"},
        "unknownPolicy": "no_signal",
        "featureSets": [
            {
                "inputAlias": "shared",
                "entryCombine": "all",
                "entryRules": [_rule("shared_ready", "sharedReady", side="both")],
                "exitCombine": "any",
                "exitRules": [],
            },
            {
                "inputAlias": "longLifecycle",
                "entryCombine": "all",
                "entryRules": [_rule("long_ready", "longReady", side="long")],
                "exitCombine": "any",
                "exitRules": [],
            },
            {
                "inputAlias": "shortLifecycle",
                "entryCombine": "all",
                "entryRules": [_rule("short_ready", "shortReady", side="short")],
                "exitCombine": "any",
                "exitRules": [],
            },
        ],
        "featureSetCombine": {"entry": "all", "exit": "any"},
    }

    result = evaluate_signal_rule_engine_feature_sets_vectorized(
        {
            "shared": shared_rows,
            "longLifecycle": long_rows,
            "shortLifecycle": short_rows,
        },
        bars,
        config,
        symbol="MNQ",
        timeframe="1m",
    )

    assert [(signal["barIndex"], signal["action"]) for signal in result.signals] == [
        (0, "BUY"),
        (1, "SELL"),
    ]


def test_v3_rejects_inert_top_level_n_of_all_fields() -> None:
    config = {
        "version": DSL_V3_VERSION,
        "combine": "n_of_all",
        "minimumMatches": 1,
        "must": [],
        "anchorInput": "entry",
        "featureSets": [],
    }

    with pytest.raises(SignalRuleEngineDslError) as error:
        compile_signal_rule_engine_config(config, available_features=set())

    assert error.value.code == "signal_rule_v3_top_level_combine_forbidden"
    assert error.value.path == "config.combine"


def test_v3_reports_an_unused_connected_feature_set_without_crashing() -> None:
    config = {
        "version": DSL_V3_VERSION,
        "anchorInput": "entry",
        "featureSets": [
            {
                "inputAlias": "entry",
                "entryRules": [],
                "exitRules": [],
            }
        ],
    }

    with pytest.raises(SignalRuleEngineDslError) as error:
        compile_signal_rule_engine_config(config, available_features=set())

    assert error.value.code == "signal_rule_v3_feature_set_unused"
    assert error.value.path == "config.featureSets[0]"
    assert "`entry`" in str(error.value)


def test_signal_template_projects_side_specific_dynamic_entry_prices() -> None:
    bars = [{"timestamp": "2026-08-28T13:40:00+00:00", "close": 100.0}]
    rows = [{"longReady": True, "shortReady": True, "longEntryPrice": 101.25, "shortEntryPrice": 98.75}]
    result = evaluate_signal_rule_engine_vectorized(
        bars,
        rows,
        {
            "version": "signal_rule_engine.dsl.v2",
            "direction": "long_short",
            "combine": "any",
            "entryRules": [
                _rule("long_ready", "longReady", side="long"),
                _rule("short_ready", "shortReady", side="short"),
            ],
            "exitRules": [],
            "signalTemplate": {
                "entryPriceBySide": {
                    "long": {"type": "feature", "ref": "longEntryPrice"},
                    "short": {"type": "feature", "ref": "shortEntryPrice"},
                }
            },
        },
        symbol="MNQ",
        timeframe="5m",
    )

    assert [(item["action"], item["entryPrice"]) for item in result.signals] == [
        ("BUY", 101.25),
        ("SELL", 98.75),
    ]


@pytest.mark.parametrize('version', ['signal_rule_engine.dsl.v1', 'signal_rule_engine.dsl.v2', DSL_V3_VERSION])
def test_explicit_feature_namespace_matches_bare_reference_in_validation_and_execution(version):
    from copy import deepcopy
    bars = _bars(2)
    rows = [{**bars[0], 'ready': False}, {**bars[1], 'ready': True}]
    rule = _rule('ready', 'feature.ready')
    if version == DSL_V3_VERSION:
        config = {'version': version, 'direction': 'long_only', 'anchorInput': 'main',
            'alignment': {'mode': 'exact', 'onMissing': 'unknown'}, 'unknownPolicy': 'no_signal',
            'featureSets': [{'inputAlias': 'main', 'entryCombine': 'all', 'entryRules': [rule], 'exitRules': []}],
            'featureSetCombine': {'entry': 'all', 'exit': 'any'}}
        def evaluate(value):
            return evaluate_signal_rule_engine_feature_sets_vectorized({'main': rows}, bars, value, symbol='MNQ', timeframe='1m')
    else:
        config = {'version': version, 'direction': 'long_only', 'combine': 'all', 'entryRules': [rule], 'exitRules': []}
        def evaluate(value):
            return evaluate_signal_rule_engine_vectorized(bars, rows, value, symbol='MNQ', timeframe='1m')
    before = deepcopy(config)
    plain = deepcopy(config)
    (plain['featureSets'][0] if version == DSL_V3_VERSION else plain)['entryRules'][0]['left']['ref'] = 'ready'
    assert evaluate(config).signals == evaluate(plain).signals
    assert [s['barIndex'] for s in evaluate(config).signals] == [1]
    assert config == before


def test_exact_legacy_feature_name_wins_over_namespace_resolution():
    bars = _bars(1)
    rows = [{**bars[0], 'ready': True, 'feature.ready': False}]
    config = {'version': DSL_VERSION, 'direction': 'long_only', 'combine': 'all',
        'entryRules': [_rule('ready', 'feature.ready')], 'exitRules': []}
    assert not evaluate_signal_rule_engine_vectorized(bars, rows, config, symbol='MNQ', timeframe='1m').signals


@pytest.mark.parametrize('ref', ['source.ready', 'input.ready', 'main.ready', 'feature.READY', 'feature.missing'])
def test_feature_namespace_does_not_guess_missing_fields_or_other_scopes(ref):
    config = {'version': DSL_VERSION, 'direction': 'long_only', 'combine': 'all',
        'entryRules': [_rule('ready', ref)], 'exitRules': []}
    with pytest.raises(SignalRuleEngineDslError) as error:
        compile_signal_rule_engine_config(config, available_features={'ready'})
    assert error.value.code == 'signal_rule_dsl_unknown_feature'
