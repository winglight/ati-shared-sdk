import pytest

from ati_shared_sdk.common.risk_ee_spec import (
    build_order_template,
    get_order_template_registry,
    get_strategy_risk_template_registry,
)
from ati_shared_sdk.common.runtime_template_selection import (
    materialize_runtime_template_selection,
    select_runtime_templates,
)
from ati_shared_sdk.common.spec_layering import validate_strategy_v3_specs
from ati_shared_sdk.common.strategy_prompt_profiles import (
    STRATEGY_MECHANISMS,
    get_strategy_prompt_profile,
    strategy_prompt_profile_registry_digest,
)


def test_every_theory_mechanism_has_one_versioned_prompt_profile() -> None:
    profiles = [get_strategy_prompt_profile(item) for item in STRATEGY_MECHANISMS]

    assert len({item.profile_id for item in profiles}) == len(STRATEGY_MECHANISMS)
    assert all(item.to_contract()["schemaVersion"] == "strategy-prompt-profile.v1" for item in profiles)
    assert len(strategy_prompt_profile_registry_digest()) == 64


def test_order_template_registry_materializes_three_registered_modes() -> None:
    registry = get_order_template_registry()

    assert set(registry) == {
        "order_template.market",
        "order_template.marketable_limit",
        "order_template.passive",
    }
    assert build_order_template("order_template.market")["entry"]["mode"] == "MARKET"
    assert build_order_template("order_template.marketable_limit")["entry"]["mode"] == "MARKETABLE_LIMIT"
    assert build_order_template("order_template.passive")["entry"]["mode"] == "PASSIVE"


def test_runtime_template_selection_materializes_valid_v3_specs_with_no_pyramid() -> None:
    selection = select_runtime_templates(
        primary_mechanism="MEAN_REVERSION",
        runtime_goals={
            "risk": ["do not pyramid"],
            "exit": ["prefer bounded holding time"],
        },
        timeframe="5m",
        asset_class="future",
    )
    materialized = materialize_runtime_template_selection(
        selection,
        symbols=["MNQ"],
        asset_class="future",
    )

    assert selection["risk"]["templateId"] == "risk_template.conservative_intraday"
    assert selection["ee"]["templateId"] == "ee_template.mean_reversion_time_stop"
    assert "order" not in selection
    risk_rules = materialized["runtimeSpecs"]["riskSpec"]["rules"]
    no_pyramid = next(item for item in risk_rules if item["ruleType"] == "max_open_positions")
    assert no_pyramid["params"] == {"maxOpenPositions": 1}
    assert materialized["runtimeSpecs"]["eeSpec"]["schemaVersion"] == "strategy-exit-lifecycle.v3"
    assert set(materialized["runtimeSpecs"]) == {"riskSpec", "eeSpec"}
    assert materialized["selection"]["schemaVersion"] == "runtime-template-selection.v1"


def test_trend_template_uses_one_sequential_main_protection_without_fixed_target() -> None:
    selection = select_runtime_templates(
        primary_mechanism="TREND_MOMENTUM",
        timeframe="5m",
        asset_class="equity",
    )
    materialized = materialize_runtime_template_selection(selection, symbols=["NVDA"])
    rules = materialized["runtimeSpecs"]["eeSpec"]["rules"]
    semantics = {item["semantic"] for item in rules if item["enabled"]}

    assert semantics == {
        "hard_stop.atr_multiple",
        "break_even.after_rr",
        "protection.staged",
    }
    staged = next(item for item in rules if item["semantic"] == "protection.staged")
    assert [item["reference"]["mode"] for item in staged["triggerParams"]["stages"]] == [
        "atr",
        "bar_retrace",
    ]


def test_strategy_v3_rejects_parallel_main_protection_rules() -> None:
    with pytest.raises(ValueError, match="only one main protection"):
        validate_strategy_v3_specs(
            risk_spec={"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
            ee_spec={
                "schemaVersion": "strategy-exit-lifecycle.v3",
                "rules": [
                    {
                        "ruleId": "trail",
                        "layer": "profit",
                        "semantic": "trailing_stop.atr",
                        "triggerParams": {"activateAtRR": 1, "atrMultiple": 2},
                    },
                    {
                        "ruleId": "giveback",
                        "layer": "profit",
                        "semantic": "profit_giveback.percent",
                        "triggerParams": {"maxGivebackPercent": 40},
                    },
                ],
            },
        )


def test_all_risk_templates_include_no_pyramid_safety_rule() -> None:
    assert all(
        "max_open_positions" in template.enabled_rules
        for template in get_strategy_risk_template_registry().values()
    )


@pytest.mark.parametrize("mechanism", sorted(STRATEGY_MECHANISMS))
def test_selected_runtime_templates_compile_to_executable_v3(mechanism):
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    selected = select_runtime_templates(primary_mechanism=mechanism, timeframe="5m", asset_class="futures")
    materialized = materialize_runtime_template_selection(selected, symbols=["MNQ"])
    compile_strategy_v3_exit(materialized["runtimeSpecs"]["eeSpec"], timeframe="5m")
