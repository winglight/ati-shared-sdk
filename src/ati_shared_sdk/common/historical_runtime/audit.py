"""Audit the complete shared replay stream without retaining bar diagnostics."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from ati_shared_sdk.common.order_lifecycle import historical_bar_close_time
import hashlib
import json
import math
from typing import Any


def _time(value):
    result = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if result.tzinfo is None:
        raise ValueError("historical_replay_clock_without_timezone")
    return result


def economic_digest(trades):
    digest = hashlib.sha256()
    fields = (
        "tradeId",
        "symbol",
        "side",
        "quantity",
        "entryTime",
        "exitTime",
        "entryPrice",
        "exitPrice",
        "grossPnl",
        "commission",
        "pnl",
        "entryOrder",
    )
    for trade in trades:
        digest.update(
            json.dumps(
                {key: trade.get(key) for key in fields},
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        )
        digest.update(b"\n")
    return digest.hexdigest()


@dataclass(frozen=True)
class SealedHistoricalEvidence:
    causal: dict[str, Any]
    trade_digest: str
    summary_digest: str

    def validate(self, trades):
        if (
            economic_digest(trades) != self.trade_digest
            or hashlib.sha256(
                json.dumps(self.causal, sort_keys=True, default=str).encode()
            ).hexdigest()
            != self.summary_digest
        ):
            raise ValueError("historical_replay_economics_changed_after_audit")


class HistoricalReplayAudit:
    """Keep entry references and scalar counts, never the complete EXIT population.

    Source identity is assigned on the producer's ordered bar clock. Duplicate
    occurrences within that clock receive distinct ordinals; revisiting or
    changing a clock is rejected. Only entry candidates can own fills/trades.
    """

    def __init__(self, *, start, end, timeframe="5m"):
        self.start, self.end = _time(start), _time(end)
        self.last_clock = None
        self.last_close = None
        self.timeframe = timeframe
        self.bars = 0
        self.sources = 0
        self.non_entries = 0
        self.entries = {}
        self.risk_checked = set()
        self.risk_blocked = set()
        self.risk_checks = 0
        self.risk_supported = True
        self.account_checks = 0
        self.account_admission_checks = []
        self.exit_checks = 0
        self.sides = Counter()
        self.flips = self.repeats = 0
        self.previous_side = None
        self.stream_digest = hashlib.sha256()
        self.issues = Counter()
        self.sealed = False
        self.account_recorder = None
        self.pending_sequences = {}
        self.current_risk_decisions = []
        self.run_identity = {}

    def source_batch(self, raw, bar, index, *, position=None, pending=None, capacity=None):
        if self.sealed:
            raise ValueError("historical_replay_audit_already_sealed")
        daily = bar.get("_dailyClock")
        clock = _time(daily["sourceLabel"] if daily is not None else bar["timestamp"])
        signal_clock = _time(daily["available"]) if daily is not None and daily["expected"] is not None else clock
        if (
            clock < self.start
            or clock > self.end
            or (self.last_clock is not None and clock <= self.last_clock)
        ):
            raise ValueError("historical_replay_source_clock_invalid")
        self.last_clock = clock
        self.last_close = historical_bar_close_time(bar, self.timeframe)
        self.bars += 1
        if raw is None:
            return raw
        rows = raw.get("_backtestCandidates", [raw])
        occurrences = Counter()
        normalized = []
        for source in rows:
            row = dict(source)
            if _time(row.get("timestamp") or row.get("time")) != signal_clock:
                raise ValueError("historical_replay_signal_clock_mismatch")
            identity = {k: v for k, v in row.items() if k != "sourceSignalKey"}
            payload = json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str)
            ordinal = occurrences[payload]
            occurrences[payload] += 1
            key = hashlib.sha256(f"{payload}:{ordinal}".encode()).hexdigest()
            row["sourceSignalKey"] = key
            row["barIndex"] = index
            self.stream_digest.update(key.encode())
            self.sources += 1
            action = str(row.get("action") or row.get("intent") or row.get("side") or "").upper()
            if action in {"BUY", "SELL", "LONG", "SHORT", "OPEN", "ENTRY", "REVERSE"}:
                side = str(row.get("side") or action).upper()
                side = (
                    "BUY"
                    if side in {"LONG", "BUY"}
                    else "SELL"
                    if side in {"SHORT", "SELL"}
                    else side
                )
                if key in self.entries:
                    raise ValueError("historical_replay_source_occurrence_repeated")
                self.entries[key] = {
                    "symbol": row.get("symbol"),
                    "side": side,
                    "timestamp": signal_clock.isoformat(),
                    "disposition": "SHORT_CIRCUITED",
                }
                if self.account_recorder is not None:
                    if capacity is not None:
                        self.account_recorder.source_portfolio(key, self.entries[key], capacity=capacity)
                    else:
                        self.account_recorder.source(key, self.entries[key], position=position, pending=pending)
                self.sides[side] += 1
                if self.previous_side is not None:
                    self.flips += side != self.previous_side
                    self.repeats += side == self.previous_side
                self.previous_side = side
            else:
                if action not in {
                    "EXIT_LONG",
                    "EXIT_SHORT",
                    "EXIT",
                    "CLOSE",
                    "HOLD",
                    "WAIT",
                    "NONE",
                }:
                    raise ValueError("historical_replay_source_action_unsupported")
                self.non_entries += 1
            normalized.append(row)
        return {**raw, "_backtestCandidates": normalized}

    def entry_gate(self, signal, *, allowed, reason, position, pending, event_time):
        recorder = self.account_recorder
        key = signal['sourceSignalKey']
        if key in {item[0] for item in recorder.contexts} or 'disposition' in recorder.sources[key]:
            return
        if reason in {'position_already_open', 'pending_order'} and not allowed:
            blocker = (position.entry_order if position is not None else pending.signal if pending is not None else {})
            recorder.disposition(key, kind='SHORT_CIRCUITED', reason=reason, phase='source_context',
                event_time=event_time, blockingSourceSignalKey=blocker.get('sourceSignalKey'),
                pendingSequence=self.pending_sequences.get(blocker.get('sourceSignalKey')))
        else:
            recorder.entry_gate(signal, allowed=allowed, reason=reason, event_time=event_time)

    def pending_submitted(self, pending, event_time):
        key = pending.signal['sourceSignalKey']
        self.pending_sequences[key] = self.account_recorder.pending(key, state='SUBMITTED',
            pending_kind='entry', event_time=str(event_time), quantity=pending.quantity)

    def pending_terminal(self, pending, event_time):
        key = pending.signal.get('sourceSignalKey')
        seq = self.pending_sequences.pop(key, None)
        if seq is not None:
            terminal = pending.state if pending.state != 'PENDING_ORDER' else 'CANCELLED'
            self.account_recorder.pending(key, state=terminal, pending_kind='entry',
                event_time=str(event_time), quantity=pending.quantity, submission_sequence=seq)

    def rule_decision(self, rule, decision):
        if self.account_recorder is not None:
            from copy import deepcopy
            from .account_evidence import evidence_digest
            self.current_risk_decisions.append({"ruleId": rule.get("ruleId"),
                "ruleDigest": evidence_digest(rule), "result": deepcopy(decision)})
        if not isinstance(decision, dict) or decision.get("decision") not in {
            "allow",
            "allowed",
            "block",
            "blocked",
            "degrade",
            "degraded",
        }:
            self.risk_supported = False

    def admitted(self, signal, session, *, estimated):
        key = signal["sourceSignalKey"]
        source = self.entries[key]
        source["disposition"] = "ADMITTED" if estimated else "ESTIMATOR_REJECTED"
        account = session.account_rule_state
        self.account_admission_checks.append(
            account is None or (not account.hard_breach and not account.session_locked)
        )

    def account_observed(self):
        self.account_checks += 1

    def risk(self, signal, *, allowed):
        key = signal.get("sourceSignalKey")
        if key not in self.entries:
            raise ValueError("historical_replay_risk_source_missing")
        self.risk_checked.add(key)
        self.risk_checks += 1
        if self.account_recorder is not None:
            self.account_recorder.sources[key]["riskDecision"] = {
                "allowed": allowed, "rules": self.current_risk_decisions}
        if not allowed:
            self.risk_blocked.add(key)
            self.entries[key]["disposition"] = "RISK_BLOCKED"

    def fill(self, key, *, quantity, price, timestamp):
        source = self.entries.get(key)
        if source is None or key not in self.risk_checked or key in self.risk_blocked:
            raise ValueError("historical_replay_fill_without_admission")
        if not math.isfinite(quantity) or quantity <= 0 or not math.isfinite(price):
            raise ValueError("historical_replay_fill_economics_invalid")
        source.update(
            disposition="FILLED",
            filledQuantity=quantity,
            entryPrice=price,
            entryTime=_time(timestamp).isoformat(),
        )

    def seal(self, *, expected_bars, trades, orders, terminal_source_position=None):
        if self.sealed or self.bars != expected_bars:
            raise ValueError("historical_replay_population_incomplete")
        checks = {
            "completeEventPopulation": self.bars == expected_bars,
            "uniqueSourceOccurrences": self.last_clock is not None or expected_bars == 0,
            "riskSourceCoverage": self.risk_checked <= self.entries.keys(),
            "riskDecisionsSupported": self.risk_supported,
            "orderSourceCoverage": True,
            "admissionClassified": all(
                row["disposition"]
                in {"SHORT_CIRCUITED", "RISK_BLOCKED", "ADMITTED", "ESTIMATOR_REJECTED", "FILLED"}
                for row in self.entries.values()
            ),
            "tradeSourceCoverage": True,
            "uniqueTradeEvents": True,
            "entryIdentityMatches": True,
            "tradeChronology": True,
            "tradeEconomics": True,
            "accountRuleEvidence": self.account_checks == expected_bars
            and all(self.account_admission_checks),
        }
        # Empty comparisons are valid only after the source stream is complete.
        # All referenced edges below are checked individually; no aggregate
        # matching count can substitute for an entry identity.

        quantities = Counter()
        trade_ids = set()
        order_keys = {order.get("sourceSignalKey") for order in orders}
        for key in order_keys:
            if key not in self.entries or key not in self.risk_checked:
                checks["orderSourceCoverage"] = False
        for trade in trades:
            key = (trade.get("entryOrder") or {}).get("sourceSignalKey")
            source = self.entries.get(key)
            if source is None or source["disposition"] != "FILLED":
                checks["tradeSourceCoverage"] = False
                continue
            quantities[key] += trade["quantity"]
            checks["entryIdentityMatches"] &= (
                trade["symbol"] == source["symbol"]
                and ("BUY" if trade["side"] == "LONG" else "SELL") == source["side"]
                and trade["entryPrice"] == source["entryPrice"]
                and _time(trade["entryTime"]) == _time(source["entryTime"])
            )
            checks["tradeChronology"] &= (
                self.start
                <= _time(trade["entryTime"])
                < _time(trade["exitTime"])
                <= (self.last_close or self.end)
            )
            checks["uniqueTradeEvents"] &= trade["tradeId"] not in trade_ids
            trade_ids.add(trade["tradeId"])
            values = [
                trade.get(k)
                for k in ("quantity", "entryPrice", "exitPrice", "pnl", "grossPnl", "commission")
            ]
            checks["tradeEconomics"] &= (
                all(
                    isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                    for v in values
                )
                and trade["quantity"] > 0
                and trade["entryPrice"] > 0
                and trade["exitPrice"] > 0
                and trade["commission"] >= 0
                and trade["side"] in {"LONG", "SHORT"}
                and isinstance(trade.get("pointValue"), (int, float))
                and not isinstance(trade.get("pointValue"), bool) and trade["pointValue"] > 0
                and math.isclose(trade["grossPnl"], (trade["exitPrice"] - trade["entryPrice"])
                    * trade["quantity"] * trade["pointValue"] * (1 if trade["side"] == "LONG" else -1), abs_tol=1e-5)
            )
        fills = {
            key: row["filledQuantity"]
            for key, row in self.entries.items()
            if row["disposition"] == "FILLED"
        }
        terminal_position = None
        if terminal_source_position is not None:
            position = terminal_source_position
            key = position.entry_order.get("sourceSignalKey")
            source = self.entries.get(key) or {}
            quantity = position.quantity
            if (key not in fills or position.symbol != source.get("symbol")
                    or ("BUY" if position.side == "LONG" else "SELL") != source.get("side")
                    or position.entry_price != source.get("entryPrice")
                    or _time(position.entry_time) != _time(source["entryTime"])
                    or not math.isfinite(quantity) or quantity <= 0):
                raise ValueError("historical_replay_terminal_position_mismatch")
            quantities[key] += quantity
            terminal_position = {"sourceSignalKey": key, "symbol": position.symbol, "side": position.side,
                "quantity": quantity, "entryPrice": position.entry_price, "entryTime": _time(position.entry_time).isoformat()}
        checks["filledEntryConservation"] = set(fills) == set(quantities) and all(
            math.isclose(qty, quantities[key], abs_tol=1e-8) for key, qty in fills.items()
        )
        checks["orderSourceCoverage"] &= order_keys == {
            key
            for key, row in self.entries.items()
            if row["disposition"] in {"ADMITTED", "ESTIMATOR_REJECTED", "FILLED"}
        }
        reasons = [name for name, passed in checks.items() if not passed]
        self.sealed = True
        causal = {
            "schemaVersion": "simulation-causal-evidence.v3",
            "status": "FAIL" if reasons else "PASS",
            "scope": "SHARED_HISTORICAL_REPLAY_STREAM",
            "source": "shared_historical_replay_core",
            "crossRunnerParity": False,
            "checks": checks,
            "missing": [],
            "reasons": reasons,
            "issueCounts": dict(self.issues),
            "sourceStreamDigest": self.stream_digest.hexdigest(),
            "sharedReplayProof": {"schemaVersion": "shared-replay-proof.v1",
                **self.run_identity,
                "startTime": self.start.isoformat(), "endTime": self.end.isoformat(),
                "timeframe": self.timeframe, "observedBars": self.bars, "expectedBars": expected_bars,
                "economicDigest": economic_digest(trades)},
            "lastObservedBarClose": self.last_close.isoformat() if self.last_close else None,
            "counts": {
                "sourceOccurrences": self.sources,
                "riskEvents": self.risk_checks,
                "orderEvents": len(orders),
                "tradeEvents": len(trades),
                "riskBlocked": len(self.risk_blocked),
                "nonEntrySignals": self.non_entries,
                "filledEntries": len(fills),
                "notAdmitted": sum(
                    row["disposition"] == "SHORT_CIRCUITED" for row in self.entries.values()
                ),
                "notFilled": sum(
                    order.get("historicalExecution", {}).get("state") == "NOT_FILLED"
                    for order in orders
                ),
                "rejectedOrders": sum(order.get("status") != "simulated" for order in orders),
            },
        }
        if self.account_recorder is not None:
            from .account_evidence import evidence_digest
            causal["sharedReplayProof"]["accountLedgerDigest"] = evidence_digest(self.account_recorder.output)
        if terminal_position is not None:
            causal["sharedReplayProof"]["terminalOpenPosition"] = terminal_position
        return SealedHistoricalEvidence(
            causal,
            economic_digest(trades),
            hashlib.sha256(json.dumps(causal, sort_keys=True, default=str).encode()).hexdigest(),
        )
