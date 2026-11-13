"""Auditable, streaming closing-equity evidence for frozen research sessions.

Context bars are never filtered here. Every replay bar is inspected, but only an
actual bar ending at an eligible frozen close can create a session observation.
Legacy calendar-day curves remain a separate, unchanged reporting interface.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.workflow_timeframes import workflow_timeframe_seconds
from ati_shared_sdk.common.market_data.session_grid import (
    canonical_matching_intervals, session_bar_starts, session_interval_manifest_fields,
)
MATCHING_INTERVAL_GRID_SCHEMA_VERSION = "session-matching-interval-grid.v1"
from .cash_ledger import replay_cash_from_trade_pnls
from .bar_coverage import (
    canonical_bar_coverage_policy, evaluate_bar_coverage, missing_bar_ranges,
    sum_bar_coverage, validate_bar_coverage, validate_session_bar_coverage,
)
from ati_shared_sdk.common.market_data.observed_bar_sessions import OBSERVATION_BASIS, EQUITY_VERSION

SESSION_EQUITY_SCHEMA_VERSION = "research-session-equity.v1"
TOLERANT_SESSION_EQUITY_SCHEMA_VERSION = "research-session-equity.v2"
OVERNIGHT_SESSION_EQUITY_SCHEMA_VERSION = "research-session-equity.v3"
OVERNIGHT_ACCOUNTING_BASIS = "SESSION_CLOSE_MTM_FEES_ON_REALIZATION"
REPLAY_COVERAGE_BASIS = "OBSERVED_PRIMARY_REPLAY_BARS"


def _utc(value: Any) -> datetime:
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("session equity requires valid timezone-aware timestamps") from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("session equity requires timezone-aware timestamps")
    return moment.astimezone(timezone.utc)


def _text(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def eligible_session_manifest(rows: Any, start: Any, end: Any) -> list[dict[str, Any]]:
    """Validate the entire frozen calendar and select only wholly covered sessions.

    Query start/end are retained in the canonical manifest: daily bar labels may
    precede their actual exchange open. Partial boundary sessions are ineligible.
    No dates are inferred from a host timezone or synthesized from weekdays.
    """
    start, end = _utc(start), _utc(end)
    if start >= end:
        raise ValueError("session equity request window is invalid")
    if not isinstance(rows, list) or not rows:
        raise ValueError("frozen session equity calendar is missing")
    result = []
    seen_dates: set[str] = set()
    previous_close = None
    previous_date = None
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("invalid frozen session equity calendar row")
        label = row.get("date")
        try:
            valid_date = isinstance(label, str) and date.fromisoformat(label).isoformat() == label
        except ValueError:
            valid_date = False
        if not valid_date:
            raise ValueError("frozen session equity calendar date is invalid")
        if label in seen_dates:
            raise ValueError(f"duplicate frozen session equity calendar date: {label}")
        seen_dates.add(label)
        opened, closed = _utc(row.get("sessionOpen")), _utc(row.get("sessionClose"))
        query_start, query_end = _utc(row.get("startTime")), _utc(row.get("endTime"))
        if not query_start <= opened < closed or query_end != closed:
            raise ValueError(f"invalid frozen session equity calendar bounds: {label}")
        if previous_close is not None and (opened < previous_close or label <= previous_date):
            raise ValueError("overlapping or unordered frozen session equity calendar rows")
        previous_close, previous_date = closed, label
        interval_fields = session_interval_manifest_fields(row)
        if start <= query_start and closed <= end:
            result.append({"date": label, "startTime": _text(query_start), "endTime": _text(query_end),
                           "sessionOpen": _text(opened), "sessionClose": _text(closed), **interval_fields})
    return result


def session_manifest_hash(rows: Sequence[Mapping[str, Any]]) -> str:
    """Hash the normalized output of eligible_session_manifest, shared with readers."""
    return hashlib.sha256(json.dumps(list(rows), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"session equity {label} is invalid")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"session equity {label} is invalid") from exc
    if not math.isfinite(number):
        raise ValueError(f"session equity {label} must be finite")
    return number


def _same(left: float, right: float) -> bool:
    # Absolute currency tolerance only: a large account must not hide real PnL.
    return math.isclose(left, right, rel_tol=0.0, abs_tol=1e-8)


def _field(value: Any, snake: str, camel: str) -> Any:
    return value.get(camel, value.get(snake)) if isinstance(value, Mapping) else getattr(value, snake, None)


def overnight_equity_allowed(execution: Any, effective_risk_spec: Any = None) -> bool:
    """Accounting must not weaken an enabled strategy/task-template day-flat rule."""
    from ati_shared_sdk.common.session_risk import no_overnight_rule_params

    source_close = execution.get("strategySessionClose") if isinstance(execution, Mapping) else getattr(execution, "strategySessionClose", None)
    if source_close is not None:
        return False
    limits = execution.get("hardLimits") if isinstance(execution, Mapping) else getattr(execution, "hardLimits", None)
    source = execution.get("sourceExecutionContract") if isinstance(execution, Mapping) else getattr(execution, "sourceExecutionContract", None)
    if source is not None:
        from ati_shared_sdk.common.source_execution_contract import SourceExecutionContract
        SourceExecutionContract.model_validate(source)
        return (not (isinstance(limits, Mapping) and limits.get("overnightAllowed") is False)
                and no_overnight_rule_params(effective_risk_spec) is None)
    return (isinstance(limits, Mapping) and limits.get("overnightAllowed") is True
            and no_overnight_rule_params(effective_risk_spec) is None)


def frozen_request_allows_overnight_equity(request: Mapping[str, Any]) -> bool:
    """Reject a day-flat risk preference in the persisted request, too."""
    if not overnight_equity_allowed(request.get("execution")):
        return False
    risk = request.get("risk") or {}
    if not isinstance(risk, Mapping):
        return False
    if risk.get("enabled") is not True:
        return risk.get("enabled") in (None, False)
    from ati_shared_sdk.common.session_risk import no_overnight_rule_params

    if no_overnight_rule_params(risk.get("spec")) is not None:
        return False
    workflow = request.get("workflowSnapshot")
    runtime = workflow.get("runtimeSpecs") if isinstance(workflow, Mapping) else None
    if not isinstance(runtime, Mapping) or not isinstance(runtime.get("riskSpec"), Mapping):
        raise ValueError("enabled Risk requires its frozen workflow spec for overnight equity verification")
    return no_overnight_rule_params(runtime["riskSpec"]) is None


class ResearchSessionEquity:
    def __init__(self, *, rows: Any, start: Any, end: Any, timeframe: str, initial_cash: float,
                 coverage_policy: Any = None, overnight_allowed: bool = False, observed_bar_policy: Any = None):
        if not isinstance(overnight_allowed, bool):
            raise ValueError("overnight eligibility must be an explicit boolean")
        self.overnight_allowed = overnight_allowed
        self.observed_bar_days = bool(isinstance(rows, list) and rows
            and all(isinstance(row, Mapping) and row.get("observationBasis") == OBSERVATION_BASIS for row in rows))
        self.accounting_timezone = rows[0].get("accountingTimezone") if self.observed_bar_days else None
        if self.observed_bar_days and (not isinstance(observed_bar_policy, Mapping)
                or observed_bar_policy.get("schemaVersion") != "research-observed-bar-days.v1"
                or observed_bar_policy.get("timezone") != self.accounting_timezone):
            raise ValueError("observed bar days require an owned execution policy")
        if self.observed_bar_days and (coverage_policy is not None or overnight_allowed):
            raise ValueError("observed bar days require explicit intraday flat accounting without calendar coverage")
        self.manifest = eligible_session_manifest(rows, start, end)
        if not self.manifest:
            raise ValueError("no complete frozen session is eligible for session equity")
        self.start, self.end = _utc(start), _utc(end)
        self.timeframe = timeframe
        seconds = workflow_timeframe_seconds(timeframe)
        if seconds is None or seconds <= 0:
            raise ValueError("unsupported timeframe for frozen session equity")
        self.step = timedelta(seconds=seconds)
        # An absent policy retains the historical strict contract. Never infer
        # tolerance from a report status, the request dates, or cached coverage.
        self.coverage_policy = (canonical_bar_coverage_policy(coverage_policy)
                                if coverage_policy is not None else None)
        self.initial_cash = _number(initial_cash, "initial cash")
        self.previous_equity = self.initial_cash
        self.previous_cash = self.initial_cash
        self.total_realized_pnl = 0.0
        # Independent evidence ledger, folded in exactly the execution kernel's
        # realization order. Never derive expected cash from an observation.
        self.realized_cash = self.initial_cash
        self.realized_cash_by_session: dict[int, float] = {}
        self.opens = [_utc(row["sessionOpen"]) for row in self.manifest]
        self.closes = [_utc(row["sessionClose"]) for row in self.manifest]
        self.labels = {_utc(row["startTime"]): index for index, row in enumerate(self.manifest)}
        self.intervals = [canonical_matching_intervals(row) for row in self.manifest]
        self.has_matching_pauses = any(len(intervals) > 1 for intervals in self.intervals)
        if self.timeframe != "1d":
            # Validate the frozen interval grid before replay, without retaining
            # all labels or manufacturing price bars for a scheduled pause.
            for row in self.manifest:
                session_bar_starts(row, self.step)
        self.observations: dict[int, dict[str, Any]] = {}
        self.bar_counts: dict[int, int] = {}
        self.observed_starts: dict[int, set[datetime]] = {}
        self.session_coverage: dict[int, dict[str, Any]] = {}
        self.outside_count = 0
        self.outside_first: datetime | None = None
        self.outside_last: datetime | None = None
        self.last_start: datetime | None = None
        self.last_end: datetime | None = None
        self.last_session: int | None = None
        self.last_exposure = False
        self.trade_count = 0
        self.trade_realizations: list[dict[str, Any]] = []
        self.realized_pnl: dict[int, float] = {}

    def _bar_bounds(self, bar: Mapping[str, Any]) -> tuple[datetime, datetime, int | None]:
        stamp = _utc(bar.get("timestamp") or bar.get("time"))
        if self.timeframe == "1d" and stamp in self.labels:
            index = self.labels[stamp]
            return self.opens[index], self.closes[index], index
        end = _utc(bar["end"]) if bar.get("end") is not None else stamp + self.step
        if end <= stamp or end > stamp + self.step:
            raise ValueError("invalid bar interval for frozen session equity")
        index = bisect_right(self.opens, stamp) - 1
        eligible = index >= 0 and self.opens[index] <= stamp < end <= self.closes[index]
        if eligible and not any(left <= stamp < end <= right for left, right in self.intervals[index]):
            raise ValueError("off-grid bar interval crosses or occupies a frozen session matching pause")
        if self.coverage_policy is not None and not eligible:
            # Context may be outside RTH, but a malformed interval overlapping
            # an eligible session cannot disappear into that diagnostic bucket.
            adjacent = {max(0, index), min(len(self.opens) - 1, index + 1)}
            if any(stamp < self.closes[item] and end > self.opens[item] for item in adjacent):
                raise ValueError("off-grid bar interval overlaps a frozen session boundary")
        return stamp, end, index if eligible else None

    def _validate_trades(self, trades: Sequence[Any], index: int | None, *,
                         opened: datetime, closed: datetime, terminal: bool = False,
                         daily_label: datetime | None = None) -> None:
        if trades and index is None and not self.overnight_allowed:
            raise ValueError("trade outside eligible frozen session equity window")
        for ordinal, trade in enumerate(trades):
            entry = _utc(_field(trade, "entry_time", "entryTime"))
            exit_time = _utc(_field(trade, "exit_time", "exitTime"))
            if self.overnight_allowed:
                if not (self.opens[0] <= entry <= exit_time <= self.closes[-1]):
                    raise ValueError("trade outside frozen MTM economic window")
                processing_start = daily_label if daily_label is not None else opened
                if daily_label is not None and (self.timeframe != "1d" or index is None
                        or daily_label != _utc(self.manifest[index]["startTime"])):
                    raise ValueError("daily processing label differs from frozen calendar")
                if not processing_start <= exit_time <= closed <= self.closes[-1]:
                    raise ValueError("trade exit is outside its processing bar")
                # Timestamp alone is ambiguous at a close: a next-bar-open fill
                # happens after the preceding bar's cash snapshot was frozen.
                trade_index = bisect_left(self.closes, closed)
                self.trade_realizations.append({"tradeIndex": self.trade_count + ordinal,
                    "sessionId": self.manifest[trade_index]["date"],
                    "barStart": _text(opened), "barEnd": _text(closed),
                    "terminalSettlement": terminal,
                    **({"dailyBarLabel": _text(daily_label)} if daily_label is not None else {})})
            else:
                if not (self.opens[index] <= entry < self.closes[index]
                        and entry <= exit_time <= self.closes[index]):
                    raise ValueError("trade crosses or falls outside an eligible frozen session")
                trade_index = index
            pnl = _number(_field(trade, "pnl", "pnl"), "trade PnL")
            self.realized_pnl[trade_index] = self.realized_pnl.get(trade_index, 0.0) + pnl
            self.total_realized_pnl += pnl
            self.realized_cash = replay_cash_from_trade_pnls(self.realized_cash, (pnl,))
            self.realized_cash_by_session[trade_index] = self.realized_cash
        self.trade_count += len(trades)

    def observe_bar(self, bar: Mapping[str, Any], *, equity: float, exposed_before: bool,
                    exposed_after: bool, trades: Sequence[Any] = (), cash: float | None = None,
                    source_open_entry_commission: float | None = None) -> None:
        opened, closed, index = self._bar_bounds(bar)
        equity = _number(equity, "observation")
        if self.last_start is not None and opened <= self.last_start:
            raise ValueError("duplicate or out-of-order replay bar in frozen session equity")
        if not self.overnight_allowed and self.last_exposure and index != self.last_session:
            raise ValueError("exposure carried outside an eligible frozen session")
        if self.overnight_allowed and any(_utc(_field(t, "exit_time", "exitTime")) > closed for t in trades):
            raise ValueError("trade evidence arrives before its exit")
        self._validate_trades(trades, index, opened=opened, closed=closed,
            daily_label=(_utc(bar.get("timestamp") or bar.get("time"))
                         if self.timeframe == "1d" and index is not None else None))
        if source_open_entry_commission is not None:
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
        if self.overnight_allowed:
            cash = _number(cash, "cash observation")
            if not _same(cash, self.realized_cash):
                raise ValueError("cash does not reconcile to realized net trade PnL")
            if not exposed_after and not _same(equity, cash):
                raise ValueError("flat MTM equity differs from cash")
        if index is None:
            between_sessions = self.overnight_allowed and self.opens[0] <= opened < closed <= self.closes[-1]
            if not between_sessions and (exposed_before or exposed_after or not _same(equity, self.previous_equity)):
                raise ValueError("nonzero equity change or exposure outside eligible frozen session equity window")
            self.outside_count += 1
            self.outside_first = self.outside_first or closed
            self.outside_last = closed
        else:
            expected_end = min(opened + self.step, self.closes[index])
            if self.timeframe != "1d" and ((opened - self.opens[index]) % self.step or closed != expected_end):
                raise ValueError("off-grid or incomplete bar interval in frozen session equity")
            if not exposed_before and not exposed_after and not trades and not _same(equity, self.previous_equity):
                raise ValueError("unexplained flat equity change in frozen session")
            self.bar_counts[index] = self.bar_counts.get(index, 0) + 1
            if self.coverage_policy is not None:
                self.observed_starts.setdefault(index, set()).add(opened)
            if closed == self.closes[index] or self.observed_bar_days:
                if index in self.observations and not self.observed_bar_days:
                    raise ValueError("duplicate closing observation for frozen session")
                row = self.manifest[index]
                self.observations[index] = {
                    "sessionId": row["date"], "date": row["date"],
                    "sessionOpen": row["sessionOpen"], "sessionClose": row["sessionClose"],
                    "observationTime": _text(closed), "equity": equity,
                    "flat": not exposed_after,
                    "source": "replay_observed_bar_day" if self.observed_bar_days else "replay_session_close",
                    "observedBarCount": self.bar_counts[index],
                }
                if self.overnight_allowed:
                    self.observations[index].update(cash=cash, unrealizedPnl=equity - cash)
                if self.coverage_policy is not None:
                    expected_grid = ((self.opens[index],) if self.timeframe == "1d" else
                                     session_bar_starts(row, self.step))
                    expected_count = len(expected_grid)
                    observed = self.observed_starts.pop(index)
                    evidence = {
                        **evaluate_bar_coverage(expected_bars=expected_count, observed_bars=len(observed)),
                        "sessionId": row["date"],
                        "missingBarRanges": missing_bar_ranges(
                            expected_grid, observed, step=self.step, session_close=self.closes[index]),
                    }
                    validate_session_bar_coverage(evidence, session_open=self.opens[index],
                        session_close=self.closes[index], timeframe=self.timeframe, observed_bars=len(observed),
                        **({"matching_intervals": row["matchingIntervals"]} if "matchingIntervals" in row else {}))
                    self.session_coverage[index] = evidence
        self.previous_equity = equity
        if self.overnight_allowed:
            self.previous_cash = cash
        self.last_start, self.last_end, self.last_session = opened, closed, index
        self.last_exposure = exposed_after

    def is_final_session_close(self, bar: Mapping[str, Any]) -> bool:
        """Only an observed final economic close may settle an overnight tail.

        The request may retain later context bars (for example a midnight end).
        Those bars cannot extend the frozen economic window or supply its price.
        """
        opened, closed, index = self._bar_bounds(bar)
        return (self.overnight_allowed and index == len(self.manifest) - 1
                and opened == self.last_start and closed == self.last_end
                and closed == self.closes[-1] and index in self.observations)

    def settle_terminal(self, bar: Mapping[str, Any], *, cash: float, trades: Sequence[Any]) -> None:
        """Replace the just-observed close with final cash, including all exit costs."""
        opened, closed, index = self._bar_bounds(bar)
        if (index is None or opened != self.last_start or closed != self.last_end
                or closed != self.closes[index] or index not in self.observations):
            raise ValueError("terminal liquidation has no actual frozen session closing observation")
        self._validate_trades(trades, index, opened=opened, closed=closed, terminal=True,
            daily_label=(_utc(bar.get("timestamp") or bar.get("time")) if self.timeframe == "1d" else None))
        cash = _number(cash, "terminal cash")
        if self.overnight_allowed:
            if not _same(cash, self.realized_cash):
                raise ValueError("terminal cash does not reconcile to realized net trade PnL")
            self.observations[index].update(cash=cash, unrealizedPnl=0.0)
            self.previous_cash = cash
        self.observations[index].update(equity=cash, flat=True)
        self.previous_equity = cash
        self.last_exposure = False

    def finalize(self, *, ending_equity: float, trade_count: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        missing = [row["date"] for index, row in enumerate(self.manifest) if index not in self.observations]
        if missing:
            raise ValueError("missing actual frozen session closing observation: " + ", ".join(missing[:5]))
        incomplete = [row["date"] for index, row in enumerate(self.manifest)
                      if self.bar_counts.get(index, 0) != (1 if self.timeframe == "1d" else
                          len(session_bar_starts(row, self.step)))]
        if incomplete and self.coverage_policy is None and not self.observed_bar_days:
            raise ValueError("incomplete frozen session replay bars: " + ", ".join(incomplete[:5]))
        replay_coverage = None
        if self.coverage_policy is not None:
            sessions = [self.session_coverage[index] for index in range(len(self.manifest))]
            replay_coverage = {
                **sum_bar_coverage(sessions), "basis": REPLAY_COVERAGE_BASIS,
                "window": {"startTime": _text(self.start), "endTime": _text(self.end)},
                "manifestHash": session_manifest_hash(self.manifest), "timeframe": self.timeframe,
                "sessions": sessions,
            }
            validate_bar_coverage(replay_coverage)
        source_accounting = hasattr(self, 'source_open_entry_commission')
        if (self.last_exposure and not source_accounting) or (not self.overnight_allowed and any(not row["flat"] for row in self.observations.values())):
            raise ValueError("unsettled exposure at frozen session close")
        ending_equity = _number(ending_equity, "ending equity")
        if self.trade_count != trade_count:
            raise ValueError("session equity trade evidence does not reconcile with replay")
        output = []
        previous = self.initial_cash
        previous_cash = self.initial_cash
        previous_expected_cash = self.initial_cash
        previous_unrealized = 0.0
        for index in range(len(self.manifest)):
            row = dict(self.observations[index])
            row["pnl"] = row["equity"] - previous
            expected_cash = self.realized_cash_by_session.get(index, previous_expected_cash)
            realized = expected_cash - previous_expected_cash
            if self.overnight_allowed:
                row["realizedPnl"] = realized
                row["unrealizedPnlChange"] = row["unrealizedPnl"] - previous_unrealized
                if not _same(row["cash"], expected_cash) or not _same(row["cash"] - previous_cash, realized) or not _same(
                        row["pnl"], realized + row["unrealizedPnlChange"]):
                    raise ValueError("session MTM change does not reconcile to realized and unrealized PnL")
                previous_cash, previous_unrealized = row["cash"], row["unrealizedPnl"]
            elif not _same(row["equity"], expected_cash) or not _same(row["pnl"], realized):
                raise ValueError("session closing equity does not reconcile with its realized trade PnL")
            previous_expected_cash = expected_cash
            previous = row["equity"]
            output.append(row)
        if not _same(previous, ending_equity) or not _same(self.previous_equity, ending_equity):
            raise ValueError(
                "session equity does not reconcile with final economic PnL "
                f"(initial={self.initial_cash!r}, observed_session={previous!r}, "
                f"observed_last={self.previous_equity!r}, expected={ending_equity!r}, "
                f"session_delta={previous - ending_equity!r}, "
                f"last_delta={self.previous_equity - ending_equity!r}, "
                f"trade_count={trade_count}, session_count={len(self.manifest)})"
            )
        contract = {
            "schemaVersion": (EQUITY_VERSION if self.observed_bar_days else
                              OVERNIGHT_SESSION_EQUITY_SCHEMA_VERSION if self.overnight_allowed else
                              TOLERANT_SESSION_EQUITY_SCHEMA_VERSION if self.coverage_policy is not None
                              else SESSION_EQUITY_SCHEMA_VERSION), "status": "VERIFIED",
            "sessionCount": len(output), "manifestHash": session_manifest_hash(self.manifest),
            "window": {"startTime": _text(self.start), "endTime": _text(self.end)},
            "initialCash": self.initial_cash, "endingEquity": ending_equity,
            "outsideSessionObservationCount": self.outside_count,
            "outsideSessionFirstObservationTime": _text(self.outside_first) if self.outside_first else None,
            "outsideSessionLastObservationTime": _text(self.outside_last) if self.outside_last else None,
        }
        if self.has_matching_pauses:
            contract["sessionGridSchemaVersion"] = MATCHING_INTERVAL_GRID_SCHEMA_VERSION
            if replay_coverage is not None:
                replay_coverage["sessionGridSchemaVersion"] = MATCHING_INTERVAL_GRID_SCHEMA_VERSION
        if self.observed_bar_days:
            contract.update(observationBasis=OBSERVATION_BASIS, timezone=self.accounting_timezone)
        if self.overnight_allowed:
            contract.update(overnightAllowed=True, accountingBasis=OVERNIGHT_ACCOUNTING_BASIS,
                            terminalFlat=True, tradeRealizations=list(self.trade_realizations))
        if source_accounting:
            contract.update(accountingBasis='source_cash_mtm_prepaid_entry_commission.v1',
                            terminalFlat=not self.last_exposure,
                            openEntryCommission=self.source_open_entry_commission)
        if replay_coverage is not None:
            contract.update(coveragePolicy=dict(self.coverage_policy), replayBarCoverage=replay_coverage)
        return output, contract



