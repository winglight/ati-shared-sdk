"""Shared execution DTO, session admission and filled-entry budget parity."""

from __future__ import annotations
import ast
import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.historical_runtime import entry_budget, models, session_policy
from historical_economics_reference import filled_entry_risk as reference_budget
from historical_economics_reference import research_session_policy as reference_session
from historical_economics_reference.config import (
    StudioBacktestExecutionConfig as ReferenceExecution,
)


def test_execution_schema_names_aliases_defaults_and_validation_are_unchanged():
    assert models.HistoricalExecutionConfig is models.StudioBacktestExecutionConfig
    assert models.HistoricalFillModel is models.StudioBacktestFillModel
    assert models.HistoricalSlippageModel is models.StudioBacktestSlippageModel
    schema = models.HistoricalExecutionConfig.model_json_schema()
    # Explicit opt-in geometry adds a strict type; legacy defaults stay unchanged.
    geometry = schema["properties"].pop("strategyEntryGeometry")
    assert geometry["default"] is None
    assert schema["$defs"].pop("StrategyEntryGeometry")["additionalProperties"] is False
    # The original schema addition is a strict optional owned-research policy;
    # absent policy must retain every legacy field/default and serialized byte.
    added = schema["properties"].pop("researchObservedBarPolicy")
    assert added["default"] is None
    assert schema["$defs"].pop("ResearchObservedBarPolicy")["additionalProperties"] is False
    assert schema == ReferenceExecution.model_json_schema()
    assert models.HistoricalExecutionConfig().model_dump(
        by_alias=True
    ) == ReferenceExecution().model_dump(by_alias=True)
    assert models.HistoricalExecutionConfig().flatten_at_end is True
    assert models.HistoricalExecutionConfig().fill_model.type == "next_bar_open"
    assert models.HistoricalExecutionConfig().initial_cash == 100000


@pytest.mark.parametrize(
    "payload",
    [
        {
            "commissionModel": "fixed:.5",
            "defaultQuantity": 3,
            "slippageModel": {"ticks": 0.25, "tickSize": 0.01},
        },
        {
            "hardLimits": {"rthOnly": True, "overnightAllowed": False, "allowShort": False},
            "researchQuantity": {"mode": "RISK_FRACTION", "riskFraction": 0.01},
        },
        {
            "marketSession": "RTH",
            "noOvernightSessionWindows": [
                {
                    "symbol": "AAPL",
                    "sessionOpen": "2026-10-16T13:30:00Z",
                    "sessionClose": "2026-10-16T20:00:00Z",
                }
            ],
        },
        {
            "fillModel": {"type": "bar_close"},
            "feeProfileId": "fee_profile.topstepx_index_futures.2026_08_02",
        },
    ],
)
def test_frozen_execution_roundtrip_retains_all_guards_and_extras(payload):
    actual = models.HistoricalExecutionConfig.model_validate(payload)
    expected = ReferenceExecution.model_validate(payload)
    assert actual.model_dump(mode="json", by_alias=True) == expected.model_dump(
        mode="json", by_alias=True
    )
    assert actual.model_fields_set == expected.model_fields_set


@pytest.mark.parametrize(
    "payload",
    [
        {"slippageModel": {"ticks": -1}},
        {"slippageModel": {"tickSize": 0}},
        {"fillModel": {"type": "instant"}},
        {"marketSession": "UNKNOWN"},
        {"maxHoldingBars": -1},
    ],
)
def test_invalid_execution_fails_with_same_validation_errors(payload):
    errors = []
    for model in [models.HistoricalExecutionConfig, ReferenceExecution]:
        with pytest.raises(ValidationError) as caught:
            model.model_validate(payload)
        errors.append(caught.value.errors(include_url=False))
    assert errors[0] == errors[1]


@pytest.mark.parametrize("legacy,timeframe", [(10, "5m"), (0, "1m"), (7, "5m"), (-1, "1m")])
def test_holding_limit_legacy_migration_is_identical(legacy, timeframe):
    results = []
    for model in [models.HistoricalExecutionConfig, ReferenceExecution]:
        config = model.model_validate({"maxHoldingMinutes": legacy})
        try:
            config.migrate_holding_limit(timeframe)
            results.append(config.model_dump(by_alias=True))
        except ValueError as exc:
            results.append(str(exc))
    assert results[0] == results[1]


def test_session_policy_module_is_mechanically_identical():
    actual = ast.parse(inspect.getsource(session_policy))
    calls = [node for node in ast.walk(actual) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "historical_session_liquidation"]
    assert len(calls) == 1
    added = [keyword for keyword in calls[0].keywords if keyword.arg == "deadline_bar_open"]
    assert len(added) == 1
    assert ast.unparse(added[0].value) == "getattr(execution, 'researchObservedBarPolicy', None) is not None"
    calls[0].keywords.remove(added[0])
    assert ast.dump(actual) == ast.dump(
        ast.parse(inspect.getsource(reference_session))
    )


@pytest.mark.parametrize(
    "name", ["trading_timezone", "daily_rules", "limit", "evaluate_entry_budget"]
)
def test_entry_budget_functions_are_mechanically_identical(name):
    assert ast.dump(ast.parse(inspect.getsource(getattr(entry_budget, name)))) == ast.dump(
        ast.parse(inspect.getsource(getattr(reference_budget, name)))
    )


@pytest.mark.parametrize(
    "reserved,filled,exclude", [(0, 0, None), (1, 0, None), (1, 1, None), (1, 1, "pending")]
)
def test_pending_capacity_and_confirmed_fills_use_same_budget(reserved, filled, exclude):
    spec = {
        "rules": {
            "preEntry": [
                {"ruleId": "daily", "type": "daily_trade_limit", "params": {"maxTradesPerDay": 2}}
            ]
        }
    }
    results = []
    for implementation in [entry_budget, reference_budget]:
        budget = implementation.FilledEntryBudget(timezone_name="America/New_York")
        if reserved:
            budget.reserve("pending", "2026-10-16T14:00:00Z", limit=2)
        if filled:
            budget.record_fill("done", "2026-10-16T14:00:00Z", quantity=1)
        results.append(
            implementation.evaluate_entry_budget(
                spec, {"timestamp": "2026-10-16T14:01:00Z"}, budget, exclude_order_id=exclude
            )
        )
    assert results[0] == results[1]
    assert results[0]


def test_timezone_contract_does_not_silently_switch_to_session_timezone():
    assert entry_budget.trading_timezone(SimpleNamespace(), "AAPL") == "UTC"
    assert (
        entry_budget.trading_timezone(SimpleNamespace(tradingTimezone="America/New_York"), "AAPL")
        == "America/New_York"
    )


def _execution():
    return models.HistoricalExecutionConfig(
        hardLimits={"rthOnly": True, "overnightAllowed": False},
        researchSessionWindows=[
            {
                "symbol": "AAPL",
                "sessionOpen": "2024-07-03T13:30:00Z",
                "sessionClose": "2024-07-03T17:00:00Z",
            }
        ],
    )


@pytest.mark.parametrize(
    "submitted,now,kind,expected",
    [
        ("2024-07-03T16:58:00Z", "2024-07-03T16:59:00Z", "MKT", True),
        ("2024-07-03T16:58:00Z", "2024-07-03T16:59:00Z", "LMT", False),
        ("2024-07-03T16:58:00Z", "2024-07-03T17:00:00Z", "MKT", False),
        ("2024-07-03T16:58:00Z", "2024-07-04T13:30:00Z", "MKT", False),
    ],
)
def test_pending_entry_cannot_resurrect_or_cross_deadline(submitted, now, kind, expected):
    for implementation in [session_policy, reference_session]:
        assert (
            implementation.pending_entry_allowed(
                _execution(), submitted, now, "1m", symbol="AAPL", order_type=kind
            )
            is expected
        )


def test_missing_settlement_tail_is_not_permission_to_flatten_arbitrary_price():
    for implementation in [session_policy, reference_session]:
        with pytest.raises(ValueError, match="no observable session-cutoff liquidation"):
            implementation.assert_complete(
                _execution(),
                "2024-07-03T14:00:00Z",
                "1m",
                datetime(2024, 7, 3, 17, tzinfo=UTC),
                symbol="AAPL",
            )
