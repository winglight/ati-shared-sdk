"""Pure coverage/session evidence against pinned Cloud f4be918d definitions."""

import ast
import inspect
from datetime import UTC, datetime, timedelta
import pytest
from ati_shared_sdk.common.historical_runtime import bar_coverage, session_equity
from historical_economics_reference import research_bar_coverage as original_coverage
from historical_economics_reference import research_session_equity as original_equity



def _replace_exact(source, old, new):
    # Audit the precise multi-interval extension; do not exempt entire methods,
    # validators, signatures, constants, or numeric calibration from parity.
    assert source.count(old) == 1, old
    return source.replace(old, new)


def _strip_interval_equity_extension(source):
    changes = [
        ("from ati_shared_sdk.common.market_data.session_grid import (\n"
         "    canonical_matching_intervals, session_bar_starts, session_interval_manifest_fields,\n"
         ")\nMATCHING_INTERVAL_GRID_SCHEMA_VERSION = \"session-matching-interval-grid.v1\"\n", ""),
        ("def eligible_session_manifest(rows: Any, start: Any, end: Any) -> list[dict[str, Any]]:",
         "def eligible_session_manifest(rows: Any, start: Any, end: Any) -> list[dict[str, str]]:"),
        ("        interval_fields = session_interval_manifest_fields(row)\n", ""),
        ('"sessionClose": _text(closed), **interval_fields})', '"sessionClose": _text(closed)})'),
        ('        if eligible and not any(left <= stamp < end <= right for left, right in self.intervals[index]):\n'
         '            raise ValueError("off-grid bar interval crosses or occupies a frozen session matching pause")\n', ""),
    ]
    for old, new in changes:
        source = _replace_exact(source, old, new)
    return source


def _strip_interval_coverage_extension(source):
    changes = [
        ("from ati_shared_sdk.common.market_data.session_grid import canonical_matching_intervals, session_bar_starts\n\n"
         "_ABSENT_INTERVALS = object()\n\n", ""),
        ("timeframe: str, observed_bars: int,\n"
         "                                  matching_intervals: Any = _ABSENT_INTERVALS) -> dict[str, Any]:",
         "timeframe: str, observed_bars: int) -> dict[str, Any]:"),
        ('    session = {"sessionOpen": opened, "sessionClose": closed}\n'
         '    if matching_intervals is not _ABSENT_INTERVALS:\n'
         '        session["matchingIntervals"] = matching_intervals\n'
         '    intervals = canonical_matching_intervals(session)\n'
         '    expected_grid = (opened,) if timeframe == "1d" else session_bar_starts(session, step)\n'
         '    expected = len(expected_grid)',
         '    expected = 1 if timeframe == "1d" else -(-(closed - opened) // step)'),
        ('        if timeframe != "1d" and not any(left <= start < end <= right for left, right in intervals):\n'
         '            raise ValueError("missing bar range crosses a scheduled session matching pause")\n', ""),
    ]
    for old, new in changes:
        source = _replace_exact(source, old, new)
    return source

def _strip_source_equity_extension(tree):
    """Pin each BUG-718 delta before the legacy cash-body allowlist runs.

    Do not exempt source methods, arbitrary keyword arguments, guard order,
    exception paths or new accountancy constants from the frozen AST gate.
    """
    def replace_at(owner, index, exact, replacement=""):
        wanted = ast.parse(exact).body
        actual = owner.body[index:index + len(wanted)]
        assert [ast.dump(n) for n in actual] == [ast.dump(n) for n in wanted]
        owner.body[index:index + len(wanted)] = ast.parse(replacement).body

    helper = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == 'overnight_equity_allowed')
    # Must come after the strategy-close prohibition and frozen hardLimits read.
    replace_at(helper, 5, '''source = execution.get("sourceExecutionContract") if isinstance(execution, Mapping) else getattr(execution, "sourceExecutionContract", None)
if source is not None:
    from ati_shared_sdk.common.source_execution_contract import SourceExecutionContract
    SourceExecutionContract.model_validate(source)
    return (not (isinstance(limits, Mapping) and limits.get("overnightAllowed") is False)
            and no_overnight_rule_params(effective_risk_spec) is None)
''')
    recorder = next(n for n in tree.body
                    if isinstance(n, ast.ClassDef) and n.name == 'ResearchSessionEquity')
    observe = next(n for n in recorder.body
                   if isinstance(n, ast.FunctionDef) and n.name == 'observe_bar')
    arg = ast.parse('def signature(*, source_open_entry_commission: float | None = None): pass').body[0].args
    assert ast.dump(observe.args.kwonlyargs[-1]) == ast.dump(arg.kwonlyargs[0])
    assert ast.dump(observe.args.kw_defaults[-1]) == ast.dump(arg.kw_defaults[0])
    observe.args.kwonlyargs.pop()
    observe.args.kw_defaults.pop()
    # Trade validation must precede prepaid-fee adjustment; reconciliation follows.
    replace_at(observe, 6, '''if source_open_entry_commission is not None:
    paid = _number(source_open_entry_commission, 'source open entry commission')
    if not self.overnight_allowed or paid < 0 or (not exposed_after and paid != 0):
        raise ValueError('invalid source prepaid entry commission')
    previous_paid = getattr(self, 'source_open_entry_commission', 0.0)
    self.source_open_entry_commission = paid
    self.realized_cash += previous_paid - paid
    if self.opens[0] <= opened < closed <= self.closes[-1]:
        self.realized_cash_by_session[bisect_left(self.closes, closed)] = self.realized_cash
elif hasattr(self, 'source_open_entry_commission'):
    raise ValueError('source entry commission policy removed')
''')
    finalize = next(n for n in recorder.body
                    if isinstance(n, ast.FunctionDef) and n.name == 'finalize')
    # Remove the tail first, preserving the exact pre-removal statement indexes.
    replace_at(finalize, 21, '''if source_accounting:
    contract.update(accountingBasis='source_cash_mtm_prepaid_entry_commission.v1',
                    terminalFlat=not self.last_exposure,
                    openEntryCommission=self.source_open_entry_commission)
''')
    replace_at(finalize, 6, '''source_accounting = hasattr(self, 'source_open_entry_commission')
if (self.last_exposure and not source_accounting) or (not self.overnight_allowed and any(not row["flat"] for row in self.observations.values())):
    raise ValueError("unsettled exposure at frozen session close")
''', '''if self.last_exposure or (not self.overnight_allowed and any(not row["flat"] for row in self.observations.values())):
    raise ValueError("unsettled exposure at frozen session close")
''')
    # Extra duplicate source policy/accounting statements cannot disappear inside
    # the older broad cash-reconciliation body allowlist below.
    forbidden = {'source_open_entry_commission', 'source_accounting',
                 'SourceExecutionContract', 'sourceExecutionContract',
                 'source_cash_mtm_prepaid_entry_commission.v1'}
    for node in ast.walk(tree):
        value = (node.id if isinstance(node, ast.Name) else
                 node.attr if isinstance(node, ast.Attribute) else
                 node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None)
        assert value not in forbidden


def _assert_session_equity_parity(source):
    current = ast.parse(_strip_interval_equity_extension(source))
    _strip_source_equity_extension(current)
    expected = ast.parse(inspect.getsource(original_equity))
    # The main-branch strategy-session-close accounting guard predates interval
    # support. Pin its exact three statements rather than exempting this helper.
    source_close_guard = ast.parse(
        'source_close = execution.get("strategySessionClose") if isinstance(execution, Mapping) else getattr(execution, "strategySessionClose", None)\n'
        'if source_close is not None:\n    return False'
    ).body
    helper = next(node for node in current.body
                  if isinstance(node, ast.FunctionDef) and node.name == "overnight_equity_allowed")
    assert [ast.dump(node) for node in helper.body[2:4]] == [ast.dump(node) for node in source_close_guard]
    del helper.body[2:4]
    # Audit exactly the observed-days extension, not arbitrary imports/signatures.
    observed_import = ast.parse(
        "from ati_shared_sdk.common.market_data.observed_bar_sessions "
        "import OBSERVATION_BASIS, EQUITY_VERSION"
    ).body[0]
    imports = [node for node in current.body if isinstance(node, ast.ImportFrom)
               and node.module == observed_import.module]
    assert len(imports) == 1
    assert ast.dump(imports[0]) == ast.dump(observed_import)
    current.body.remove(imports[0])
    recorder = next(node for node in current.body
                    if isinstance(node, ast.ClassDef) and node.name == "ResearchSessionEquity")
    initializer = next(node for node in recorder.body
                       if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    extension = ast.parse("def extension(*, observed_bar_policy: Any = None): pass").body[0].args
    assert ast.dump(initializer.args.kwonlyargs[-1]) == ast.dump(extension.kwonlyargs[0])
    assert ast.dump(initializer.args.kw_defaults[-1]) == ast.dump(extension.kw_defaults[0])
    initializer.args.kwonlyargs.pop()
    initializer.args.kw_defaults.pop()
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


def test_session_equity_changes_only_allowlisted_cash_reconciliation_methods():
    _assert_session_equity_parity(inspect.getsource(session_equity))


@pytest.mark.parametrize("old,new", [
    ("import OBSERVATION_BASIS, EQUITY_VERSION", "import OBSERVATION_BASIS, EQUITY_VERSION, MARKER"),
    ("observed_bar_policy: Any = None", "observed_bar_policy: Any = False"),
    ("observed_bar_policy: Any = None", "observed_bar_policy: str = None"),
    ("overnight_allowed: bool = False", "overnight_allowed: bool = True"),
    ("abs_tol=1e-8", "abs_tol=1e-7"),
    ('"research-session-equity.v1"', '"research-session-equity.v99"'),
    ('"session-matching-interval-grid.v1"', '"session-matching-interval-grid.v2"'),
    ('left <= stamp < end <= right', 'left <= stamp <= end <= right'),
    ('interval_fields = session_interval_manifest_fields(row)', 'interval_fields = {}'),
])
def test_session_equity_parity_rejects_unapproved_mutations(old, new):
    source = inspect.getsource(session_equity)
    assert source.count(old) == 1
    with pytest.raises(AssertionError):
        _assert_session_equity_parity(source.replace(old, new))


def _assert_coverage_parity(source):
    current = ast.parse(_strip_interval_coverage_extension(source))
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


def test_every_core_coverage_function_and_constant_is_mechanically_identical():
    _assert_coverage_parity(inspect.getsource(bar_coverage))


@pytest.mark.parametrize("old,new", [
    ("matching_intervals: Any = _ABSENT_INTERVALS", "matching_intervals: Any = None"),
    ("left <= start < end <= right", "left <= start <= end <= right"),
    ("expected = len(expected_grid)", "expected = len(expected_grid) - 1"),
    ("missing * 200 <= expected", "missing * 100 <= expected"),
    ("MAX_MISSING_BAR_RATIO = 0.005", "MAX_MISSING_BAR_RATIO = 0.01"),
])
def test_interval_coverage_allowlist_rejects_semantic_drift(old, new):
    source = inspect.getsource(bar_coverage)
    assert source.count(old) == 1
    with pytest.raises(AssertionError):
        _assert_coverage_parity(source.replace(old, new))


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


def _observed_tracker(*, observed=True, policy=None, **options):
    opened = datetime(2026, 10, 16, 13, 30, tzinfo=UTC)
    closed = opened + timedelta(minutes=3)
    row = dict(date="2026-10-16", startTime=opened.isoformat(), endTime=closed.isoformat(),
               sessionOpen=opened.isoformat(), sessionClose=closed.isoformat())
    if observed:
        row.update(observationBasis=session_equity.OBSERVATION_BASIS, accountingTimezone="UTC")
    return session_equity.ResearchSessionEquity(
        rows=[row], start=opened, end=closed, timeframe="1m", initial_cash=100000,
        observed_bar_policy=policy, **options), opened


_OBSERVED_POLICY = {"schemaVersion": "research-observed-bar-days.v1", "timezone": "UTC"}


@pytest.mark.parametrize("policy", [None, {}, {**_OBSERVED_POLICY, "timezone": "America/New_York"},
                                    {**_OBSERVED_POLICY, "schemaVersion": "unknown"}])
def test_observed_equity_requires_matching_explicit_policy(policy):
    with pytest.raises(ValueError, match="require an owned execution policy"):
        _observed_tracker(policy=policy)


@pytest.mark.parametrize("options", [{"overnight_allowed": True},
                                     {"coverage_policy": bar_coverage.BAR_COVERAGE_POLICY}])
def test_observed_equity_does_not_mix_calendar_or_overnight_accounting(options):
    with pytest.raises(ValueError, match="require explicit intraday flat accounting"):
        _observed_tracker(policy=_OBSERVED_POLICY, **options)


@pytest.mark.parametrize("observed", [True, False])
def test_sparse_observations_require_observed_policy_and_preserve_economics(observed):
    tracker, opened = _observed_tracker(observed=observed, policy=_OBSERVED_POLICY)
    # Observe only the final bar: opt-in changes coverage, not cash reconciliation.
    tracker.observe_bar({"timestamp": opened + timedelta(minutes=2), "close": 100},
                        equity=100000, exposed_before=False, exposed_after=False)
    if not observed:
        with pytest.raises(ValueError, match="incomplete frozen session replay bars"):
            tracker.finalize(ending_equity=100000, trade_count=0)
        return
    rows, contract = tracker.finalize(ending_equity=100000, trade_count=0)
    assert len(rows) == 1
    assert rows[0]["equity"] == 100000 and rows[0]["pnl"] == 0 and rows[0]["flat"] is True
    assert rows[0]["source"] == "replay_observed_bar_day"
    assert contract["schemaVersion"] == session_equity.EQUITY_VERSION
    assert contract["observationBasis"] == session_equity.OBSERVATION_BASIS
    assert contract["timezone"] == "UTC" and contract["status"] == "VERIFIED"
    assert "coveragePolicy" not in contract and "overnightAllowed" not in contract
    with pytest.raises(ValueError, match="does not reconcile with final economic PnL"):
        tracker.finalize(ending_equity=100001, trade_count=0)


@pytest.mark.parametrize('old,new', [
    ('sourceExecutionContract', 'unverifiedSourceExecutionContract'),
    ('        SourceExecutionContract.model_validate(source)\n', ''),
    ('limits.get("overnightAllowed") is False', 'limits.get("overnightAllowed") is True'),
    ('source_open_entry_commission: float | None = None', 'source_open_entry_commission: float | None = 0.0'),
    ('source_open_entry_commission: float | None = None', 'source_open_entry_commission: Any = None'),
    ("paid = _number(source_open_entry_commission, 'source open entry commission')", 'paid = source_open_entry_commission'),
    ('not self.overnight_allowed or paid < 0 or (not exposed_after and paid != 0)', 'paid < 0'),
    ('previous_paid - paid', 'paid - previous_paid'),
    ('self.opens[0] <= opened < closed <= self.closes[-1]', 'self.opens[0] < opened < closed <= self.closes[-1]'),
    ("elif hasattr(self, 'source_open_entry_commission'):\n            raise ValueError('source entry commission policy removed')", ''),
    ('(self.last_exposure and not source_accounting)', 'False'),
    ("accountingBasis='source_cash_mtm_prepaid_entry_commission.v1'", "accountingBasis='source_cash_mtm_prepaid_entry_commission.v2'"),
    ('terminalFlat=not self.last_exposure', 'terminalFlat=True'),
    ('openEntryCommission=self.source_open_entry_commission', 'openEntryCommission=0.0'),
])
def test_source_equity_ast_gate_rejects_unapproved_source_mutations(old, new):
    source = inspect.getsource(session_equity)
    # Some field names intentionally occur in both Mapping/attribute lookup.
    assert old in source
    with pytest.raises(AssertionError):
        _assert_session_equity_parity(source.replace(old, new))


def test_source_equity_ast_gate_rejects_moving_fee_adjustment_before_trade_validation():
    source = inspect.getsource(session_equity)
    begin = source.index('        if source_open_entry_commission is not None:')
    end = source.index('        if self.overnight_allowed:', begin)
    adjustment = source[begin:end]
    moved = source[:begin] + source[end:]
    target = moved.index('        self._validate_trades(trades, index, opened=opened, closed=closed,')
    moved = moved[:target] + adjustment + moved[target:]
    with pytest.raises(AssertionError):
        _assert_session_equity_parity(moved)


def test_source_equity_ast_gate_rejects_additional_source_logic_inside_legacy_allowlist():
    source = inspect.getsource(session_equity)
    # This insertion would be silently erased if finalize were blanket exempted.
    extra = '        if source_accounting:\n            self.source_open_entry_commission = 0.0\n'
    changed = _replace_exact(source, '        return output, contract\n', extra + '        return output, contract\n')
    with pytest.raises(AssertionError):
        _assert_session_equity_parity(changed)
