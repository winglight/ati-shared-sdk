"""Exact parity against test-only frozen Cloud f4be918d economic methods."""

from __future__ import annotations
import ast
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import inspect
from pathlib import Path
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.historical_runtime import economics as shared
from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin
from ati_shared_sdk.common.historical_runtime.state import _OpenPosition, _ReplaySession
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from historical_economics_reference import research_execution_policy as legacy_policy
from historical_economics_reference import research_session_policy as legacy_session
from historical_economics_reference.config import StudioBacktestExecutionConfig
from historical_economics_reference.filled_entry_risk import trading_timezone
from historical_economics_reference.runner import StudioBacktestRunner as LegacyRunner

START = datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
CLOSE = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def freeze_non_economic_ids_and_wall_clock(monkeypatch):
    # Existing EE diagnostics allocate random IDs and wall-clock triggeredAt.
    # Freeze their inputs; compare all fields without dropping any evidence.
    from ati_shared_sdk.common import ee_engine

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return START.astimezone(tz or UTC)

    monkeypatch.setattr(
        ee_engine, "uuid4", lambda: SimpleNamespace(hex="0123456789abcdef0123456789abcdef")
    )
    monkeypatch.setattr(ee_engine, "datetime", FrozenDatetime)


class SharedOwner(HistoricalEconomicsMixin):
    _historical_policies = SimpleNamespace(
        session_policy=legacy_session, trading_timezone=trading_timezone
    )
    _coerce_timestamp = staticmethod(LegacyRunner._coerce_timestamp)


def state(**execution):
    return SimpleNamespace(
        request=SimpleNamespace(
            execution=StudioBacktestExecutionConfig(**execution),
            symbols=["AAPL"],
            timeframe="5m",
            unified_runtime_shadow=None,
        ),
        trades=[],
        markers=[],
    )


def spec():
    return ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "strategyEESpec": {
                "layers": {
                    "risk": [
                        {
                            "ruleId": "risk",
                            "layer": "risk",
                            "type": "hard_stop",
                            "params": {"mode": "percent", "value": 0.01},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "profit",
                            "layer": "profit",
                            "type": "take_profit",
                            "params": {"rr": 2},
                        }
                    ],
                }
            },
        }
    )


def snapshot(result, s):
    position, cash = result
    return {
        "position": asdict(position) if position else None,
        "cash": cash,
        "trades": [row.model_dump(mode="json", by_alias=True) for row in s.trades],
        "markers": s.markers,
    }


def exercise(owner_type, *, side="BUY", quantity=10, partial=None, protection=None, **execution):
    owner = owner_type()
    s = state(**execution)
    result = owner._apply_signal(
        state=s,
        signal={
            "action": side,
            "intent": "OPEN",
            "symbol": "AAPL",
            "quantity": quantity,
            "routeKey": "route-a",
            "routeEpisodeId": "episode-a",
            "producerNodeId": "node-a",
            "timestamp": START.isoformat(),
            "sourceSignalKey": "source-a",
        },
        bar={"timestamp": START, "open": 100, "high": 100.5, "low": 99.5, "close": 100},
        bar_index=0,
        fill_price=100,
        cash=100000,
        position=None,
        ee_spec=spec(),
        ee_atr=None,
        point_value=1,
    )
    position, cash = result
    if position is None:
        return snapshot(result, s)
    owner._update_excursion(position, 102 if side == "BUY" else 98)
    owner._update_excursion(position, 99 if side == "BUY" else 101)
    if protection:
        return snapshot(
            owner._close_if_stop_or_target_hit(
                state=s,
                position=position,
                bar={"timestamp": START + timedelta(minutes=5), **protection},
                cash=cash,
                point_value=1,
            ),
            s,
        )
    if partial is not None:
        position, cash = owner._apply_exit_fill(
            state=s,
            position=position,
            bar={"timestamp": START + timedelta(minutes=5)},
            fill_price=101,
            fill_quantity=partial,
            cash=cash,
            point_value=1,
            reason="partial_take_profit",
            ee_rule_id="profit",
        )
    if position is not None:
        position, cash = owner._close_position(
            state=s,
            position=position,
            bar={"timestamp": CLOSE - timedelta(minutes=5)},
            price=103,
            cash=cash,
            point_value=1,
            reason="RTH_END",
            ee_rule_id=None,
            exit_time=CLOSE,
        )
    return snapshot((position, cash), s)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("partial", [None, 2, 5, 10, 0])
@pytest.mark.parametrize(
    "fees",
    [
        {},
        {"commissionModel": "ibkr_default"},
        {"commissionPerContract": 0.12},
        {"commissionModel": "fixed:0.6"},
    ],
)
def test_open_partial_terminal_rounds_are_exact(side, partial, fees):
    args = dict(side=side, partial=partial, slippageModel={"ticks": 0.5, "tickSize": 0.01}, **fees)
    actual = exercise(SharedOwner, **args)
    assert actual == exercise(LegacyRunner, **args)
    assert actual["position"] is None
    expected_cash = 100000
    for trade in actual["trades"]:
        expected_cash += trade["pnl"]
    assert actual["cash"] == expected_cash
    assert all(t["entryTime"] < t["exitTime"] for t in actual["trades"])
    if partial != 10:
        assert actual["trades"][-1]["exitTime"] == "2026-10-16T20:00:00Z"
        assert actual["trades"][-1]["exitReason"] == "RTH_END"


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize(
    "bar",
    [
        {"open": 100, "high": 104, "low": 96, "close": 100},
        {"open": 95, "high": 97, "low": 94, "close": 96},
        {"open": 105, "high": 106, "low": 104, "close": 105},
        {"open": 100, "high": 100.01, "low": 99.99, "close": 100},
    ],
)
def test_stop_target_collision_and_gap_preserve_evidence(side, bar):
    args = dict(
        side=side,
        protection=bar,
        commissionModel="ibkr_default",
        slippageModel={"ticks": 1.5, "tickSize": 0.01},
    )
    assert exercise(SharedOwner, **args) == exercise(LegacyRunner, **args)


@pytest.mark.parametrize(
    "side,execution",
    [
        ("SELL", {"hardLimits": {"allowShort": False}}),
        ("BUY", {"hardLimits": {"maxGrossLeverage": 0.001}}),
        ("BUY", {"hardLimits": {"maxPositionFraction": 0.001}}),
        ("BUY", {"researchQuantity": {"mode": "FIXED", "fixed": 4}}),
        ("BUY", {"researchQuantity": {"mode": "RISK_FRACTION", "riskFraction": 0.001}}),
        (
            "BUY",
            {
                "researchQuantity": {
                    "mode": "AUTO_ASSET",
                    "assetClass": "equity",
                    "cheapEquityUnits": 25,
                    "equityUnits": 3,
                    "cheapPriceThreshold": 50,
                }
            },
        ),
        (
            "BUY",
            {
                "hardLimits": {"rthOnly": True, "overnightAllowed": False},
                "researchSessionWindows": [
                    {
                        "symbol": "AAPL",
                        "sessionOpen": START.isoformat(),
                        "sessionClose": CLOSE.isoformat(),
                    }
                ],
            },
        ),
    ],
)
def test_frozen_limits_and_sizing_are_preserved(side, execution):
    assert exercise(SharedOwner, side=side, **execution) == exercise(
        LegacyRunner, side=side, **execution
    )


@pytest.mark.parametrize(
    "intent", ["CLOSE", "EXIT", "EXIT_LONG", "EXIT_SHORT", "REDUCE", "HOLD", "UNKNOWN"]
)
def test_exit_like_signal_never_reenters_via_entry_helper(intent):
    for owner in (SharedOwner(), LegacyRunner()):
        s = state()
        assert owner._apply_signal(
            state=s,
            signal={"intent": intent, "side": "BUY"},
            bar={"timestamp": START},
            bar_index=0,
            fill_price=100,
            cash=100000,
            position=None,
            ee_spec=None,
            ee_atr=None,
            point_value=1,
        ) == (None, 100000)
        assert s.trades == s.markers == []


def test_reverse_signal_does_not_bypass_ee_close_owner():
    for owner in (SharedOwner(), LegacyRunner()):
        s = state(allowPyramiding=True)
        position = _OpenPosition("AAPL", "LONG", 5, START, 100)
        assert owner._apply_signal(
            state=s,
            signal={"intent": "REVERSE", "side": "SELL"},
            bar={"timestamp": START},
            bar_index=0,
            fill_price=100,
            cash=100000,
            position=position,
            ee_spec=None,
            ee_atr=None,
            point_value=1,
        ) == (position, 100000)
        assert s.trades == s.markers == []


@pytest.mark.parametrize("symbol", ["MNQ", "NQ"])
def test_fee_profile_matches_original_decimal_kernel(symbol):
    execution = StudioBacktestExecutionConfig(
        feeProfileId="fee_profile.topstepx_index_futures.2026_08_02"
    )
    kwargs = dict(entry_price=20000, exit_price=20010)
    assert SharedOwner()._backtest_fill_commissions(
        execution, symbol, 2, **kwargs
    ) == LegacyRunner()._backtest_fill_commissions(execution, symbol, 2, **kwargs)


def test_partial_entry_commission_is_allocated_once():
    actual = exercise(SharedOwner, partial=5, commissionModel="ibkr_default")
    assert [t["commission"] for t in actual["trades"]] == [1.5, 1.5]
    assert sum(t["commission"] for t in actual["trades"]) == 3


@pytest.mark.parametrize(
    "primary,fallback,approved,high",
    [
        ("MKT", False, False, 98),
        ("LMT", False, False, 100),
        ("LMT", False, False, 98),
        ("LMT", True, True, 98),
        ("LMT", True, False, 98),
    ],
)
def test_order_runner_retries_limit_touch_and_fallback(
    monkeypatch, primary, fallback, approved, high
):
    from ati_shared_sdk.common.order_runner import planner

    monkeypatch.setattr(
        planner, "uuid4", lambda: SimpleNamespace(hex="0123456789abcdef0123456789abcdef")
    )
    order = {
        "schemaVersion": "order.v2",
        "orderSpecId": "exit-1",
        "exitProtection": {
            "enabled": True,
            "tickSize": 0.01,
            "trigger": {"preExitTicks": 0},
            "execution": {
                "primaryOrderType": primary,
                "maxInitialSlippageTicks": 0.1,
                "retry": {"maxAttempts": 2, "widenTicksPerAttempt": 0.1},
                "marketFallback": {"enabled": fallback, "approved": approved},
            },
        },
    }
    args = dict(
        order_spec=order,
        signal={
            "signalId": "fixed-id",
            "action": "SELL",
            "symbol": "AAPL",
            "positionSide": "LONG",
            "targetStopPrice": 99,
        },
        quantity=3,
        price=98,
        bar={"open": 98, "high": high, "low": 97, "close": 98},
    )
    result = SharedOwner()._resolve_order_runner_backtest_fill(**args)
    assert result == LegacyRunner()._resolve_order_runner_backtest_fill(**args)
    if primary == "MKT":
        assert result[0] == 98
    elif not fallback and high == 98:
        assert result[0] is None
    elif fallback and approved:
        assert result[0] == 98 and result[1]["fallbackUsed"]


@pytest.mark.parametrize("limit,count,expected", [(1, 0, True), (1, 1, False), (3, 2, True)])
def test_daily_entry_risk_and_observer_are_not_skipped(limit, count, expected):
    results = []
    for cls in (LegacyRunner, SharedOwner):
        owner = cls()
        observed = []
        owner._historical_observer = SimpleNamespace(
            rule_decision=lambda r, d: observed.append((r, d))
        )
        s = state()
        session = _ReplaySession(cash=100000, point_value=1, equity_peak=100000)
        session.risk_trade_count_by_day = {"2026-10-16": count}
        risk = {
            "rules": {
                "preEntry": [
                    {
                        "ruleId": "daily",
                        "type": "daily_trade_limit",
                        "params": {"maxTradesPerDay": limit},
                    }
                ]
            }
        }
        result = owner._entry_risk_allows(
            risk,
            {"symbol": "AAPL", "action": "BUY", "timestamp": START.isoformat()},
            s.request,
            session,
        )
        results.append((result, observed))
    assert results[0] == results[1]
    assert results[1][0] is expected
    assert results[1][1]


@pytest.mark.parametrize(
    "side,rule",
    [
        ("LONG", {"type": "max_position_age", "params": {"maxSeconds": 60}}),
        ("SHORT", {"type": "max_unrealized_loss", "params": {"maxLoss": 2}}),
    ],
)
def test_position_risk_decisions_match(side, rule):
    args = dict(
        position=_OpenPosition("AAPL", side, 10, START, 100),
        bar={"timestamp": START + timedelta(minutes=5), "close": 101},
        point_value=1,
        timeframe="5m",
    )
    risk = {"rules": {"position": [{"ruleId": "position-risk", **rule}]}}
    assert SharedOwner()._position_risk_exit_decision(
        risk, **args
    ) == LegacyRunner()._position_risk_exit_decision(risk, **args)


def test_missing_explicit_session_policy_fails_closed():
    with pytest.raises(AttributeError, match="_historical_policies"):
        HistoricalEconomicsMixin()._apply_signal(
            state=state(),
            signal={"action": "BUY"},
            bar={"timestamp": START},
            bar_index=0,
            fill_price=100,
            cash=100000,
            position=None,
            ee_spec=None,
            ee_atr=None,
            point_value=1,
        )


@pytest.mark.parametrize(
    "name",
    [
        "frozen_entry_quantities",
        "frozen_risk_quantity",
        "size_frozen_position",
        "frozen_entry_limit_reason",
        "frozen_short_entry_blocked",
        "apply_frozen_account_limits",
    ],
)
def test_frozen_guard_code_is_mechanically_identical(name):
    current = inspect.getsource(getattr(shared, name))
    if name in {"frozen_entry_limit_reason", "frozen_short_entry_blocked"}:
        # Only the native field projection differs; the guard calculations,
        # order and rejection reasons remain mechanically legacy-identical.
        assert current.count("_frozen_hard_limits(execution)") == 1
        current = current.replace("_frozen_hard_limits(execution)",
            'execution.model_dump(mode="python", by_alias=True).get("hardLimits")')
    if name == "size_frozen_position":
        # BUG381 intentionally rejects fractional futures after frozen sizing.
        # Every surrounding risk/limit operation remains legacy-identical.
        reviewed = "    quantity = executable_quantity(position.symbol, quantity)\n"
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, "", 1)
    assert ast.dump(ast.parse(current)) == ast.dump(
        ast.parse(inspect.getsource(getattr(legacy_policy, name)))
    )


def test_production_dependency_graph_excludes_cloud_live_and_broker_clients():
    imports = [
        n
        for n in ast.walk(ast.parse(Path(shared.__file__).read_text()))
        if isinstance(n, (ast.Import, ast.ImportFrom))
    ]
    modules = [
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in imports
        for a in (n.names if isinstance(n, ast.Import) else [None])
    ]
    assert all("strategy_studio_service" not in (n or "") for n in modules)
    assert all(
        not any(
            w in (n or "").split(".")
            for w in ("broker", "orders", "repository", "deployment", "cloud_common")
        )
        for n in modules
    )


@pytest.mark.parametrize(
    "name",
    [
        name
        for name in HistoricalEconomicsMixin.__dict__
        if name.startswith("_")
        and not name.startswith("__")
        and name != "_historical_trade_record_type"
    ],
)
def test_all_economic_methods_have_only_whitelisted_adapter_changes(name):
    _assert_economic_method_parity(
        name, inspect.getsource(getattr(HistoricalEconomicsMixin, name))
    )


def _assert_economic_method_parity(name, current):
    import textwrap

    legacy = inspect.getsource(getattr(LegacyRunner, name))
    current = current.replace("HistoricalEconomicsMixin.", "StudioBacktestRunner.")
    current = current.replace("self._historical_trade_record_type(", "StudioBacktestTradeRecord(")
    current = current.replace(
        "self._historical_policies.session_policy.runtime_context(",
        "session_policy.runtime_context(",
    )
    current = current.replace(
        "self._historical_policies.session_policy.entry_time(", "frozen_entry_time("
    )
    current = current.replace("self._historical_policies.trading_timezone(", "trading_timezone(")

    if name == "_close_position":
        current = _normalize_reviewed_close_extensions(current)

    # REQ175 adds an opt-in native portfolio exposure input. Normalize only
    # its exact reviewed additions; legacy defaults and all other AST nodes
    # remain identical. Real max1/2/5 lots and risk limits are tested separately.
    if name == "_close_position":
        reviewed = (
            '        if getattr(state.request.execution, "entryCapacitySpec", None) is not None:\n'
            '            # Opt-in portfolios need the real lot/order binding on every native\n'
            "            # consumer's trade row, including ordinary Backtest reports. Keep\n"
            '            # the default single-entry serialization unchanged.\n'
            '            shadow_trade_evidence.setdefault("entryOrder", dict(entry_order))\n'
        )
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, "", 1)
    if name in {"_entry_risk_allows", "_apply_signal"}:
        addition = "        portfolio_positions: Any = None,\n"
        assert current.count(addition) == 1
        current = current.replace(addition, "", 1)
    if name == "_entry_risk_allows":
        reviewed = 'positions_by_symbol={symbol: sum(p.quantity * (1 if p.side == "LONG" else -1) for p in portfolio_positions)} if portfolio_positions is not None else {symbol: 0.0},'
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, 'positions_by_symbol={symbol: 0.0},', 1)
    if name == "_apply_signal":
        reviewed = '\n'.join([
            '        held = portfolio_positions if portfolio_positions is not None else ([position] if position is not None else [])',
            '        existing_notional = sum(abs(p.quantity * fill_price * point_value) for p in held)',
            '        entry_equity = cash',
            '        for held_position in held:',
            '            entry_equity += (fill_price - held_position.entry_price) * held_position.quantity * point_value * (1 if held_position.side == "LONG" else -1)',
        ]) + '\n'
        original = '\n'.join([
            '        existing_notional = abs(position.quantity * fill_price * point_value) if position else 0.0',
            '        entry_equity = cash',
            '        if position is not None:',
            '            entry_equity += (fill_price - position.entry_price) * position.quantity * point_value * (1 if position.side == "LONG" else -1)',
        ]) + '\n'
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, original, 1)
        for reviewed in (
            '        if getattr(state.request.execution, "entryCapacitySpec", None) is not None and quantity != 1:\n            raise ValueError("entry_capacity_requires_one_contract_signal")\n',
            '        if getattr(state.request.execution, "entryCapacitySpec", None) is not None and new_position.quantity != 1:\n            raise ValueError("entry_capacity_requires_one_contract_sizing")\n',
        ):
            assert current.count(reviewed) == 1
            current = current.replace(reviewed, "", 1)

    # BUG381 is a reviewed economic correction, not an adapter-only rename:
    # futures fills must be whole contracts. Whitelist the exact boundaries;
    # equities still compare against the immutable legacy economic fixtures,
    # while test_historical_contract_quantities covers the new futures behavior.
    reviewed_quantity_changes = {
        "_ee_exit_quantity": [
            ('        symbol: str = "",\n', ""),
            ('        position_quantity = executable_quantity(symbol, position_quantity)\n', ""),
            ('return executable_quantity(symbol, min(max(position_quantity * ratio, 0.0), position_quantity), reduction=True)',
             'return min(max(position_quantity * ratio, 0.0), position_quantity)'),
            ('return executable_quantity(symbol, min(float(quantity), position_quantity), reduction=True)',
             'return min(float(quantity), position_quantity)'),
        ],
        "_apply_exit_fill": [
            ('        position.quantity = executable_quantity(position.symbol, position.quantity)\n', ""),
            ('        quantity = executable_quantity(position.symbol, quantity)\n', ""),
        ],
        "_close_position": [
            ('        position.quantity = executable_quantity(position.symbol, position.quantity)\n', ""),
        ],
    }
    for reviewed, original in reviewed_quantity_changes.get(name, []):
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, original, 1)

    if name == "_point_value":
        # BUG380: frozen equity/ETF identity intentionally precedes symbol-based
        # futures inference. Whitelist only this exact reviewed adapter; the
        # legacy fallback and every other AST node remain strictly compared.
        # Scope, identity, fallback and restoration are covered behaviorally.
        reviewed = (
            "        from .instrument_context import frozen_instrument_value\n"
            '        frozen = frozen_instrument_value(symbol, "pointValue")\n'
            "        if frozen is not None:\n"
            "            return float(frozen)\n"
        )
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, "", 1)

    if name == "_commission_rate":
        # BUG377 removes the duplicate fee table without repricing historical
        # model-only runs. Explicit current defaults use v2; no-profile replay
        # uses immutable v1. Behavioral cases are in test_ibkr_fee_profile_versions.
        reviewed = '        if model in {"ibkr_default", "ibkr", "interactive_brokers"}:\n            if resolve_index_future_point_value(symbol) is not None:\n                # Model-only execution predates versioned profiles and must\n                # replay with legacy v1 economics. New defaults select v2\n                # explicitly; never silently reprice a frozen no-profile run.\n                root = extract_index_future_root(symbol)\n                if root not in FEE_PROFILE_IBKR_DEFAULT_V1.components[0].product_rates:\n                    # Preserve legacy model-only pricing for other index futures.\n                    return "per_contract", IBKR_DEFAULT_FUTURES_COMMISSION\n                charge = calculate_fill_fees(FEE_PROFILE_IBKR_DEFAULT_V1, FeeFill(\n                    product=symbol, assetClass="FUT", side="buy", quantity=1, price=1,\n                ))\n                return "per_contract", float(charge.total)\n            return "per_share", IBKR_DEFAULT_US_STOCK_PER_SHARE_COMMISSION\n'
        original = '        if model in {"ibkr_default", "ibkr", "interactive_brokers"}:\n            root = extract_index_future_root(symbol)\n            if resolve_index_future_point_value(symbol) is not None:\n                rate = IBKR_DEFAULT_MICRO_FUTURES_COMMISSION if root in MICRO_FUTURES_ROOTS else IBKR_DEFAULT_FUTURES_COMMISSION\n                return "per_contract", rate\n            return "per_share", IBKR_DEFAULT_US_STOCK_PER_SHARE_COMMISSION\n'
        assert current.count(reviewed) == 1
        current = current.replace(reviewed, original, 1)

    if name == "_entry_risk_allows":
        # This reviewed adapter change binds the existing live EE stop context.
        # Keep the rest of the legacy AST exact; behavioral coverage lives in
        # test_pretrade_risk_binding and actual-graph Cloud consumer parity.
        current = current.replace("        exit_engine_spec: Any = None,\n", "")
        current = current.replace("        entry_atr: float | None = None,\n", "")
        start = current.index("        from ati_shared_sdk.common.pretrade_risk import bind_pretrade_risk_rule")
        end = current.index("        rules = risk_spec.get", start)
        current = current[:start] + current[end:]
        current = current.replace(
            "bind_pretrade_risk_rule(rule, scope=scope, exit_engine_spec=exit_engine_spec)", "rule")
        current = current.replace("signal=risk_signal", "signal=signal")
        # Opt-in remaining-session admission is verified separately against real
        # owner account facts. Normalize only its exact reviewed addition here.
        reviewed_account_admission = """                account_risk = None
                if (rule.get('params') or {}).get('riskBudgetScope') == 'remaining_session_after_fees':
                    from ati_shared_sdk.common.pretrade_risk import ExecutionAccountRiskSnapshot
                    quantity = abs(float(signal.get('quantity') or request.execution.default_quantity or 1.))
                    fee = self._round_trip_commission(request.execution, symbol, quantity,
                        entry_price=float(signal.get('close') or signal.get('price') or 0.))
                    try:
                        account_risk = ExecutionAccountRiskSnapshot.from_owner(session.account_rule_state,
                            symbol=symbol, timestamp=signal.get('timestamp'), cash=entry_cash,
                            round_trip_commission=fee)
                    except (ValueError, TypeError):
                        pass  # The shared rule fails closed when owner facts are unavailable.
"""
        for addition in (reviewed_account_admission,
                         "        entry_cash: float | None = None,\n",
                         "                        'executionAccountRiskSnapshot': account_risk,\n"):
            assert current.count(addition) == 1
            current = current.replace(addition, "", 1)

    # Absolute partial targets deliberately add one entry-reference binding.
    # Live and full/chunked historical replay certify the opt-in behavior.
    if name == "_apply_signal":
        partial_binding = (
            "            if ee_spec.strategy_ee_spec is not None and any(\n"
            "                rule.enabled and resolve_ee_rule_semantic(rule.type,rule.params)=='partial_take_profit.reference_price'\n"
            "                for rule in ee_spec.strategy_ee_spec.layers.profit\n"
            "            ):\n"
            "                bind_ee_entry_references(ee_spec, ee_context, signal)\n"
        )
        assert current.count(partial_binding) == 1
        current = current.replace(partial_binding, "", 1)

    # New reference-target behavior has its own fill/cost/replay tests. Strip
    # only these exact reviewed additions; every legacy AST remains compared.
    reviewed_reference_changes = {
        "_apply_signal": [
            ("        reference_take_profit = has_reference_take_profit(ee_spec)\n", ""),
            ('        if (state.request.execution.fill_model.type == "bar_close" and (reference_take_profit\n'
             '                or str(signal.get("orderType") or "MKT").upper() in {"MKT", "MARKET"})):\n'
             '            entry_time = max(entry_time, self._bar_close_timestamp(bar, state.request.timeframe))\n', ""),
            ("if not reference_take_profit and effective_stop_price", "if effective_stop_price"),
            ('risk=EERiskState(\n'
             '                    effectiveStopPrice=effective_stop_price,\n'
             '                    initialTakeProfitPrice=reference_take_profit_price_from_signal(signal, ee_spec),\n'
             '                )', 'risk=EERiskState(effectiveStopPrice=effective_stop_price)'),
            ('        if reference_take_profit:\n'
             '            new_position.entry_order["referenceTakeProfitProtection"] = True\n', ""),
        ],
        "_close_position": [
            ('        entry_exit = (getattr(position, "entry_order", None) or {}).get("entryProtectionExit", {})\n'
             '        immediate_protection = (\n'
             '            isinstance(entry_exit, Mapping) and entry_exit.get("reason") == reason\n'
             '            and exit_time == position.entry_time\n'
             '        )\n', ""),
            (" and not immediate_protection", ""),
        ],
        "_close_if_stop_or_target_hit": [
            ('        entry_exit = (getattr(position, "entry_order", None) or {}).get("entryProtectionExit")\n'
             '        if isinstance(entry_exit, Mapping):\n'
             '            # Protection starts at the actual slipped fill, not at the earlier\n'
             '            # execution bar open or any pre-entry excursion. Keep both fills.\n'
             '            return self._close_position(\n'
             '                state=state, position=position, bar=bar, price=position.entry_price,\n'
             '                cash=cash, point_value=point_value, reason=entry_exit["reason"],\n'
             '                ee_rule_id=entry_exit.get("ruleId"), exit_time=position.entry_time,\n'
             '            )\n'
             '        if (getattr(position, "entry_order", None) or {}).get("referenceTakeProfitProtection") and position.entry_time >= self._bar_close_timestamp(bar, state.request.timeframe):\n'
             '            return position, cash\n', ""),
        ],
        "_initialize_exit_targets": [
            ('        decision = targets.get("entryDecision")\n'
             '        if decision is not None and decision.action.type == "EXIT_POSITION":\n'
             '            position.entry_order["entryProtectionExit"] = {\n'
             '                "reason": decision.action.reason, "ruleId": decision.source.rule_id,\n'
             '            }\n', ""),
        ],
    }
    for addition, original in reviewed_reference_changes.get(name, []):
        assert addition in current
        current = current.replace(addition, original)

    # Reviewed passive observations read the decision/fill facts already owned
    # here. event_trace only writes its ContextVar sidecar: it does not mutate
    # signal, decision, position, cash or trade. Normalize these exact imports
    # and calls, preserving every branch, return, calculation and state write.
    # Do not remove arbitrary emit_trace calls or statements by node type/name.
    reviewed_passive_trace_calls = {
        "_entry_risk_allows": [
            ('                    from .event_trace import emit_trace, trace_source_key\n'
             "                    emit_trace('RISK', timestamp=signal.get('timestamp'), source_key=trace_source_key(signal),\n"
             "                        allowed=False, ruleId=rule.get('ruleId'), decision=decision)\n"),
            ('        from .event_trace import emit_trace, trace_source_key\n'
             "        emit_trace('RISK', timestamp=signal.get('timestamp'), source_key=trace_source_key(signal), allowed=True)\n"),
        ],
        "_close_position": [
            ('        from .event_trace import emit_trace\n'
             "        emit_trace('EE' if ee_rule_id else 'EXIT', timestamp=exit_time,\n"
             "            source_key=position.entry_order.get('sourceSignalKey'),\n"
             "            orderId=position.entry_order.get('nativeOrderId'), tradeId=trade.trade_id,\n"
             '            ruleId=ee_rule_id, reason=reason, quantity=position.quantity, price=price,\n'
             '            grossPnl=gross_pnl, commission=commission, netPnl=pnl)\n'),
        ],
    }
    for addition in reviewed_passive_trace_calls.get(name, []):
        assert current.count(addition) == 1
        current = current.replace(addition, "", 1)

    class AdapterImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            if node.module in {"research_session_policy", "research_execution_policy"}:
                return None
            return node

    assert ast.dump(AdapterImports().visit(ast.parse(textwrap.dedent(current)))) == ast.dump(
        AdapterImports().visit(ast.parse(textwrap.dedent(legacy)))
    )


def _normalize_reviewed_close_extensions(current):
    # BUG-718 (80afbcf) prepays entry commission and permits source protective
    # fills at entry time. 728d4c0 adds the passive causal receipt. These are
    # explicit extensions to the immutable f4be918d baseline, not legacy adapter
    # renames. Pin their exact bodies AND their neighboring statements: moving
    # a guard/observation or changing a fee must still fail the frozen AST gate.
    # Behavioral coverage: source_execution_replay, source_fee_actual_replay,
    # causal_entry_observation, and the close-boundary cases below.
    immediate_prefix = (
        '        entry_exit = (getattr(position, "entry_order", None) or {}).get("entryProtectionExit", {})\n'
        '        immediate_protection = (\n'
        '            isinstance(entry_exit, Mapping) and entry_exit.get("reason") == reason\n'
        '            and exit_time == position.entry_time\n'
        '        )\n'
    )
    source_immediate = (
        "        if (getattr(state.request.execution, 'sourceExecutionContract', None) is not None\n"
        "                and reason in {'source_stop', 'source_target'}\n"
        "                and bar['timestamp'] >= position.entry_time and exit_time == position.entry_time):\n"
        '            immediate_protection = True\n'
    )
    time_guard = '        if exit_time <= position.entry_time and not immediate_protection:\n'
    observation = (
        '        from .causal_entry_observation import observe_native_trade\n'
        '        observe_native_trade(position, trade)\n'
    )
    prepaid_return = (
        '        prepaid = 0.0\n'
        "        if getattr(state.request.execution, 'sourceExecutionContract', None) is not None:\n"
        "            prepaid = position.entry_order.get('sourceEntryCommissionPaid')\n"
        '            if prepaid != entry_commission:\n'
        "                raise ValueError('source_execution_entry_commission_checkpoint_mismatch')\n"
        '        return None, cash + pnl + prepaid\n'
    )
    changes = [
        (immediate_prefix + source_immediate + time_guard, immediate_prefix + time_guard),
        ('        )\n' + observation + '        state.trades.append(trade)\n',
         '        )\n        state.trades.append(trade)\n'),
        ('        )\n' + prepaid_return, '        )\n        return None, cash + pnl\n'),
    ]
    for reviewed, original in changes:
        assert current.count(reviewed) == 1, "Unreviewed historical close extension"
        current = current.replace(reviewed, original, 1)
    return current


@pytest.mark.parametrize(
    "old,new",
    [
        ("and reason in {'source_stop', 'source_target'}", "and reason in {'source_stop', 'source_target', 'RTH_END'}"),
        ("and bar['timestamp'] >= position.entry_time", "and bar['timestamp'] <= position.entry_time"),
        ("and exit_time == position.entry_time):", "and exit_time <= position.entry_time):"),
        ("'sourceExecutionContract', None) is not None", "'sourceExecutionContract', None) is None"),
        ('        observe_native_trade(position, trade)\n', '        observe_native_trade(position, trade)\n        observe_native_trade(position, trade)\n'),
        ('observe_native_trade(position, trade)', 'observe_native_trade(trade, position)'),
        ('        observe_native_trade(position, trade)\n        state.trades.append(trade)\n',
         '        state.trades.append(trade)\n        observe_native_trade(position, trade)\n'),
        ('if prepaid != entry_commission:', 'if prepaid < entry_commission:'),
        ('cash + pnl + prepaid', 'cash + pnl - prepaid'),
        ('        return None, cash + pnl + prepaid\n', '        cash += 1\n        return None, cash + pnl + prepaid\n'),
        ('gross_pnl - commission', 'gross_pnl + commission'),
        ('position.quantity * multiplier * point_value', 'position.quantity * multiplier'),
    ],
)
def test_close_parity_rejects_extension_and_legacy_economic_mutations(old, new):
    current = inspect.getsource(HistoricalEconomicsMixin._close_position)
    assert old in current
    with pytest.raises(AssertionError):
        _assert_economic_method_parity('_close_position', current.replace(old, new))


def _source_close_state():
    from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
    from test_source_execution_replay import binding, contract

    source = contract()
    s = state()
    s.request.symbols = ['MNQ']
    s.request.execution = HistoricalExecutionConfig(
        sourceExecutionContract=source, sourceExecutionHistoryBinding=binding(source),
        initialCash=10000, defaultQuantity=1, flattenAtEnd=False,
        commissionModel='cash_per_contract', commissionPerContract=0.5,
        fillModel={'type': 'bar_close'}, slippageModel={'type': 'fixed_ticks', 'ticks': 0},
    )
    return s


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
@pytest.mark.parametrize(
    'source,reason,bar_minutes,exit_seconds,expected_minutes',
    [
        (True, 'source_stop', 0, 0, 0),
        (True, 'source_target', 0, 0, 0),
        (False, 'source_stop', 0, 0, 5),
        (True, 'source_reverse', 0, 0, 5),
        (True, 'RTH_END', 0, 0, 5),
        (True, 'source_stop', 0, -1, 5),
        (True, 'source_stop', -5, 0, None),
    ],
)
def test_source_immediate_close_has_exact_time_and_reason_boundary(
    side, source, reason, bar_minutes, exit_seconds, expected_minutes
):
    s = _source_close_state() if source else state(commissionPerContract=0.5)
    position = _OpenPosition('MNQ', side, 1, START, 100)
    position.entry_order['sourceEntryCommissionPaid'] = 0.5
    args = dict(
        state=s, position=position, bar={'timestamp': START + timedelta(minutes=bar_minutes)},
        price=101 if side == 'LONG' else 99, cash=9999.5 if source else 10000,
        point_value=2, reason=reason, ee_rule_id='source-test' if source else None,
        exit_time=START + timedelta(seconds=exit_seconds),
    )
    if expected_minutes is None:
        with pytest.raises(ValueError, match='exit must be later'):
            SharedOwner()._close_position(**args)
        assert s.trades == s.markers == []
        return
    result = SharedOwner()._close_position(**args)
    trade = s.trades[0]
    assert result == (None, 10001)
    assert trade.exit_time == START + timedelta(minutes=expected_minutes)
    assert trade.holding_seconds == expected_minutes * 60
    assert trade.grossPnl == 2 and trade.commission == 1 and trade.pnl == 1


@pytest.mark.parametrize('paid', [None, 0, 0.25, 0.75, 1])
def test_source_close_rejects_missing_or_mismatched_prepaid_entry_fee(paid):
    s = _source_close_state()
    position = _OpenPosition('MNQ', 'LONG', 1, START, 100)
    if paid is not None:
        position.entry_order['sourceEntryCommissionPaid'] = paid
    with pytest.raises(ValueError, match='source_execution_entry_commission_checkpoint_mismatch'):
        SharedOwner()._close_position(
            state=s, position=position, bar={'timestamp': START + timedelta(minutes=5)},
            price=101, cash=9999.5, point_value=2, reason='source_target', ee_rule_id=None,
        )


def test_neutral_trade_record_retains_original_field_aliases_and_validation():
    from historical_economics_reference.runner import StudioBacktestTradeRecord

    def fields(cls):
        return {
            name: (field.alias, field.annotation, field.is_required(), field.default)
            for name, field in cls.model_fields.items()
        }

    assert fields(shared.HistoricalTradeFact) == fields(StudioBacktestTradeRecord)
    assert shared.HistoricalTradeFact.model_config == StudioBacktestTradeRecord.model_config


@pytest.mark.parametrize("symbol, expected", [
    ("ES", 50.0), ("MES", 5.0), ("MNQ", 2.0), ("AAPL", 1.0),
    ("UNKNOWN", 1.0),
])
def test_point_value_without_frozen_context_preserves_legacy_economics(symbol, expected):
    assert HistoricalEconomicsMixin._point_value(symbol) == expected
    assert HistoricalEconomicsMixin._point_value(symbol) == LegacyRunner._point_value(symbol)


@pytest.mark.parametrize("mutation", [
    ('return float(resolve_index_future_point_value(symbol) or 1.0)',
     'return float(resolve_index_future_point_value(symbol) or 2.0)'),
    ('return float(frozen)', 'return float(frozen) * 2'),
])
def test_point_value_ast_whitelist_rejects_unreviewed_economic_changes(monkeypatch, mutation):
    original_getsource = inspect.getsource

    def mutated_getsource(obj):
        source = original_getsource(obj)
        if obj is HistoricalEconomicsMixin._point_value:
            assert source.count(mutation[0]) == 1
            return source.replace(*mutation, 1)
        return source

    monkeypatch.setattr(inspect, "getsource", mutated_getsource)
    with pytest.raises(AssertionError):
        test_all_economic_methods_have_only_whitelisted_adapter_changes("_point_value")


@pytest.mark.parametrize("name, original, changed", [
    ("_ee_exit_quantity", "reduction=True", "reduction=False"),
    ("_apply_exit_fill", "position.quantity - quantity", "position.quantity - quantity * 2"),
    ("_close_position", "gross_pnl - commission", "gross_pnl + commission"),
])
def test_quantity_whitelist_still_rejects_unreviewed_economic_changes(monkeypatch, name, original, changed):
    original_getsource = inspect.getsource

    def mutated_getsource(obj):
        source = original_getsource(obj)
        if obj is getattr(HistoricalEconomicsMixin, name):
            assert original in source
            return source.replace(original, changed, 1)
        return source

    monkeypatch.setattr(inspect, "getsource", mutated_getsource)
    with pytest.raises(AssertionError):
        test_all_economic_methods_have_only_whitelisted_adapter_changes(name)
