"""Pure coverage/session evidence against pinned Cloud f4be918d definitions."""

import ast
import inspect
from datetime import UTC, datetime, timedelta
import pytest
from ati_shared_sdk.common.historical_runtime import bar_coverage, session_equity
from historical_economics_reference import research_bar_coverage as original_coverage
from historical_economics_reference import research_session_equity as original_equity


def test_session_equity_changes_only_allowlisted_cash_reconciliation_methods():
    current = ast.parse(inspect.getsource(session_equity))
    expected = ast.parse(inspect.getsource(original_equity))
    # The new read-only close predicate does not change any original validator.
    # Its replay integration is exercised by terminal session tail regressions.
    for node in ast.walk(current):
        if isinstance(node, ast.ClassDef) and node.name == "ResearchSessionEquity":
            node.body = [method for method in node.body if not (
                isinstance(method, ast.FunctionDef) and method.name == "is_final_session_close")]
    # Ordered trade-cash evidence intentionally evolves the extracted recorder.
    # Its input/calendar/numeric validators and public call contract stay exact;
    # accounting behavior is covered by test_historical_cash_ledger, including
    # corruption rejection and the unchanged absolute reconciliation tolerance.
    allowed = {"__init__", "_validate_trades", "observe_bar", "settle_terminal", "finalize"}
    for tree in (current, expected):
        tree.body = [node for node in tree.body
                     if not (isinstance(node, ast.ImportFrom) and node.module == "cash_ledger")]
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in ("bar_coverage", "research_bar_coverage"):
                node.module = "coverage_core"
            if isinstance(node, ast.ClassDef) and node.name == "ResearchSessionEquity":
                assert allowed <= {method.name for method in node.body if isinstance(method, ast.FunctionDef)}
                for method in node.body:
                    if isinstance(method, ast.FunctionDef) and method.name in allowed:
                        method.body = [ast.Pass()]
    # All other bodies, helpers, constants, imports and method signatures remain
    # mechanically identical to the frozen reference.
    assert ast.dump(current) == ast.dump(expected)


def test_every_core_coverage_function_and_constant_is_mechanically_identical():
    current = ast.parse(inspect.getsource(bar_coverage))
    original = ast.parse(inspect.getsource(original_coverage))

    def definitions(tree):
        result = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                result[node.name] = ast.dump(node)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        result[target.id] = ast.dump(node)
        return result

    wanted = definitions(current)
    frozen = definitions(original)
    assert set(frozen) - set(wanted) == {"slice_bar_coverage", "validate_source_bar_coverage"}
    assert all(source == frozen[name] for name, source in wanted.items())


@pytest.mark.parametrize(
    "count,missing,admitted", [(200, 1, True), (199, 1, False), (201, 1, True), (390, 0, True)]
)
def test_exact_coverage_admission_boundary(count, missing, admitted):
    expected = original_coverage.evaluate_bar_coverage(
        expected_bars=count, observed_bars=count - missing
    )
    actual = bar_coverage.evaluate_bar_coverage(expected_bars=count, observed_bars=count - missing)
    assert actual == expected
    assert actual["coverageComplete"] is admitted


@pytest.mark.parametrize("tolerant,missing", [(False, 0), (True, 0), (True, 1)])
def test_closing_equity_contract_is_exact_not_recomputed(tolerant, missing):
    opened = datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
    closed = opened + timedelta(minutes=200)
    row = {
        "date": "2026-10-16",
        "startTime": opened.isoformat(),
        "endTime": closed.isoformat(),
        "sessionOpen": opened.isoformat(),
        "sessionClose": closed.isoformat(),
    }
    outputs = []
    for impl in [session_equity, original_equity]:
        tracker = impl.ResearchSessionEquity(
            rows=[row],
            start=opened,
            end=closed,
            timeframe="1m",
            initial_cash=100000,
            coverage_policy=bar_coverage.BAR_COVERAGE_POLICY if tolerant else None,
        )
        for i in range(200):
            if missing and i == 20:
                continue
            tracker.observe_bar(
                {"timestamp": opened + timedelta(minutes=i), "close": 100},
                equity=100000,
                exposed_before=False,
                exposed_after=False,
            )
        outputs.append(tracker.finalize(ending_equity=100000, trade_count=0))
    assert outputs[0] == outputs[1]
    assert outputs[0][1]["status"] == "VERIFIED"


def test_core_has_no_cloud_context_storage_or_broker_import():
    for module in [session_equity, bar_coverage]:
        imports = [
            n
            for n in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(n, ast.ImportFrom)
        ]
        assert all(
            not (n.module or "").startswith(("cloud_", "strategy_studio_service")) for n in imports
        )
