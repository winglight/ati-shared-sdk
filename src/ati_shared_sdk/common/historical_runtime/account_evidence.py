"""Record native account decisions without participating in execution policy.

The sparse journal is an account-decision attestation, not a replay of the full
market equity path. All state changes and realized settlements are retained;
unchanged observations are retained only when a source decision references them.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any, Mapping, Sequence

ACCOUNT_RULE_EVIDENCE_VERSION = "simulation-account-rule-evidence.v1"
ACCOUNT_RULE_EVIDENCE_CONTEXT_KEY = "__cloudResearchAccountEvidenceVersion__"


def evidence_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str, allow_nan=False).encode()).hexdigest()


def account_evidence_enabled(request: Any) -> bool:
    context = getattr(request, "worker_context", {}) or {}
    return (not context.get("__cloudResearchV3__") or
            context.get(ACCOUNT_RULE_EVIDENCE_CONTEXT_KEY) == ACCOUNT_RULE_EVIDENCE_VERSION)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def account_rule_configuration(risk_spec: Mapping[str, Any], execution: Any,
                               pre_fold_evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Describe the exact effective spec; do not invent additional rule support."""
    raw = execution.model_dump(mode="json", by_alias=True)
    initial = float(execution.initial_cash)
    limits = raw.get("hardLimits") or {}
    fraction = _finite(limits.get("maxDailyLossFraction"))
    groups = risk_spec.get("rules") or {}
    # Match SDK selection order. Only matching account-scope session-loss rules
    # with the same threshold can be covered by this one native state machine.
    selected = None
    for rows in groups.values():
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            continue
        for rule in rows:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            params = rule.get("params") or {}
            if rule.get("type") == "period_loss_limit" and params.get("window") == "trading_session":
                selected = rule
                break
        if selected is not None:
            break
    amount = _finite((selected or {}).get("params", {}).get("amount"))
    rules = []
    for rule in groups.get("account", []):
        if not isinstance(rule, Mapping) or rule.get("enabled") is False:
            continue
        params = rule.get("params") or {}
        if (rule.get("type") != "period_loss_limit" or params.get("window") != "trading_session"
                or params.get("action") not in {None, "", "flatten_and_lock_session"}
                or not rule.get("ruleId") or amount is None or amount <= 0
                or _finite(params.get("amount")) != amount):
            continue
        descriptor = {"ruleId": rule["ruleId"], "type": "period_loss_limit", "scope": "account",
                      "params": copy.deepcopy(params)}
        rules.append({**descriptor, "ruleDigest": evidence_digest(descriptor)})
    return {"initialCash": initial, "maxDailyLossFraction": fraction,
            "derivedDailyLossAmount": initial * fraction if fraction is not None else None,
            "effectiveDailyLossAmount": amount,
            "sessionTimezone": "America/Chicago", "sessionReopenTime": "17:00",
            "riskSpec": copy.deepcopy(dict(risk_spec)), "riskSpecDigest": evidence_digest(risk_spec),
            **({"entryCapacitySpec": raw["entryCapacitySpec"]} if raw.get("entryCapacitySpec") is not None else {}),
            "currency": raw.get("currency"),
            "currencySource": "execution.currency" if raw.get("currency") is not None else "unspecified",
            **copy.deepcopy(dict(pre_fold_evidence or {})), "rules": rules}


def account_rule_requirements(risk_spec: Mapping[str, Any], execution: Any,
                              pre_fold_evidence: Mapping[str, Any] | None = None) -> dict[str, Any]:
    configuration = account_rule_configuration(risk_spec, execution, pre_fold_evidence)
    return {"configurationDigest": evidence_digest(configuration), "rules": configuration["rules"]}


def order_identity(order: Mapping[str, Any]) -> dict[str, Any]:
    return {key: order[key] for key in ("sourceSignalKey", "timestamp", "symbol", "side", "eventId",
            "intentId", "commandId", "clientOrderId", "strategyIntentId", "positionGroupId",
            "instrumentId", "executionTargetId") if order.get(key) is not None}


class AccountDecisionRecorder:
    """Passive observer. No method advances AccountRuleState or changes a trade."""

    def __init__(self, *, output: dict[str, Any], risk_spec: Mapping[str, Any], execution: Any,
                 signals: list[dict[str, Any]], risk_events: list[dict[str, Any]] | None,
                 order_events: list[dict[str, Any]],
                 pre_fold_evidence: Mapping[str, Any] | None = None) -> None:
        configuration = account_rule_configuration(risk_spec, execution, pre_fold_evidence)
        output.update(schemaVersion=ACCOUNT_RULE_EVIDENCE_VERSION, source="native_account_rule_state",
                      scope="ACCOUNT_DECISION_ATTESTATION", configuration=configuration,
                      configurationDigest=evidence_digest(configuration), sources={}, journal=[],
                      capturePolicy="all_state_changes_settlements_source_decisions_and_first_post_fill")
        self.output = output
        self.sources = output["sources"]
        self.journal = output["journal"]
        self._sequence = 0
        self._retained: set[int] = set()
        self._advance_count = 0
        self._advance_hash = hashlib.sha256()
        self._previous_state = None
        self.latest: dict[str, Any] | None = None
        self.bar_observation: dict[str, Any] | None = None
        self._risks = risk_events or []
        self._orders = order_events
        self._non_entry_count = 0
        for row in (risk_events if risk_events is not None else signals):
            if str(row.get("action") or row.get("side") or "").upper() not in {"BUY", "SELL"}:
                self._non_entry_count += 1
                continue
            key = row.get("sourceSignalKey")
            if not key:
                continue
            self.sources.setdefault(key, {"schemaVersion": ACCOUNT_RULE_EVIDENCE_VERSION,
                "sourceSignalKey": key, "configurationDigest": output["configurationDigest"],
                "orderIdentity": None})
        for order in order_events:
            proof = self.sources.get(order.get("sourceSignalKey"))
            if proof is not None:
                proof["orderIdentity"] = order_identity(order)
        for risk in self._risks:
            key = risk.get("sourceSignalKey")
            if str(risk.get("side") or "").upper() not in {"BUY", "SELL"}:
                continue
            elif str(risk.get("decision") or "").lower() in {"block", "blocked", "reject", "rejected"}:
                self.disposition(key, kind="SHORT_CIRCUITED", reason="risk_blocked",
                    phase="risk_policy", event_time=risk.get("timestamp"),
                    blockingRuleIds=[r.get("ruleId") for r in risk.get("ruleResults", [])
                                     if isinstance(r, Mapping) and str(r.get("decision") or "").lower()
                                     in {"block", "blocked", "reject", "rejected"}])
        for order in order_events:
            if str(order.get("status") or "").lower() != "simulated":
                self.disposition(order.get("sourceSignalKey"), kind="SHORT_CIRCUITED",
                    reason="order_rejected", phase="order_estimation", event_time=order.get("timestamp"))

    def _event(self, kind: str, phase: str, event_time: Any, **fields: Any) -> dict[str, Any]:
        self._sequence += 1
        return {"sequence": self._sequence, "kind": kind, "phase": phase,
                "eventTime": str(event_time) if event_time is not None else None, **fields}

    def _retain(self, event: dict[str, Any] | None) -> None:
        if event is not None and event["sequence"] not in self._retained:
            self.journal.append(event)
            self._retained.add(event["sequence"])

    @staticmethod
    def position_identity(position: Any) -> dict[str, Any] | None:
        if position is None:
            return None
        return {"sourceSignalKey": position.entry_order.get("sourceSignalKey"), "side": position.side,
                "quantity": position.quantity, "entryPrice": position.entry_price,
                "pointValue": position.point_value}

    def advance(self, state: Any, transition: Any, *, phase: str, event_time: Any,
                position: Any = None, settled_trade: Mapping[str, Any] | None = None,
                bar: Mapping[str, Any], positions: Any = None) -> None:
        source_key = (position.entry_order.get("sourceSignalKey") if position is not None else None)
        proof = self.sources.get(source_key)
        first_post_fill = (phase == "bar_account_observation" and proof is not None and
                           proof.get("fillSequence") is not None and "firstPostFillSequence" not in proof)
        first_post_fill_keys = []
        if positions is not None:
            for lot in positions:
                key = lot.entry_order.get("sourceSignalKey")
                candidate = self.sources.get(key)
                if (phase == "bar_account_observation" and candidate is not None
                        and candidate.get("fillSequence") is not None and "firstPostFillSequence" not in candidate):
                    first_post_fill_keys.append(key)
            first_post_fill = bool(first_post_fill_keys)
        if first_post_fill:
            phase = "post_fill_account_observation"
        event = self._event("advance", phase, event_time,
            timestamp=transition.timestamp, sessionDate=transition.session_date,
            sessionStartBalance=float(state.session_start_balance), equity=transition.equity,
            balance=transition.balance, effectiveDailyLossAmount=_finite(state.daily_loss_amount),
            equityFloor=_finite(transition.equity_floor), hardBreach=transition.hard_breach,
            sessionLocked=transition.session_locked, newHardBreach=transition.new_hard_breach,
            newSessionLock=transition.new_session_lock, action=transition.action,
            sourceSignalKey=source_key, position=self.position_identity(position),
            barClock={"timestamp": str(bar.get("timestamp") or bar.get("time")),
                      **({"end": str(bar["end"])} if bar.get("end") is not None else {})})
        if positions is not None:
            event["positions"] = [self.position_identity(lot) for lot in positions]
            event["postFillSourceSignalKeys"] = first_post_fill_keys
        if settled_trade is not None:
            event.update(settledTradeId=settled_trade["tradeId"], settledPnl=settled_trade["pnl"],
                         settledQuantity=settled_trade["quantity"])
        state_key = (event["sessionDate"], event["sessionStartBalance"], event["balance"],
                     event["equityFloor"], event["hardBreach"], event["sessionLocked"])
        if state_key != self._previous_state or phase == "realized_settlement" or first_post_fill:
            self._retain(event)
        self._previous_state = state_key
        self.latest = event
        if phase != "realized_settlement":
            self.bar_observation = event
        if positions is not None:
            for key in first_post_fill_keys:
                self.sources[key]["firstPostFillSequence"] = event["sequence"]
        elif first_post_fill:
            proof["firstPostFillSequence"] = event["sequence"]
        self._advance_count += 1
        self._advance_hash.update(json.dumps(event, sort_keys=True, separators=(",", ":"),
                                            allow_nan=False).encode() + b"\n")

    def admission(self, order: Mapping[str, Any], *, allowed: bool, event_time: Any) -> None:
        key = order.get("sourceSignalKey")
        proof = self.sources.get(key)
        if proof is None:
            return
        self._retain(self.bar_observation)
        self._retain(self.latest)
        event = self._event("admission", "account_entry_gate", event_time, sourceSignalKey=key,
            allowed=bool(allowed), barObservationSequence=(self.bar_observation or {}).get("sequence"),
            stateSequence=(self.latest or {}).get("sequence"))
        self._retain(event)
        proof["admission"] = {k: v for k, v in event.items() if k not in {"kind", "sourceSignalKey"}}
        self.disposition(key, kind="ADMITTED" if allowed else "BLOCKED",
                         reason="account_gate_allowed" if allowed else "account_risk_locked",
                         phase="account_entry_gate", event_time=event_time)

    def disposition(self, source_key: Any, *, kind: str, reason: str, phase: str,
                    event_time: Any, **details: Any) -> None:
        proof = self.sources.get(source_key)
        if proof is None:
            return
        self._retain(self.bar_observation)
        self._retain(self.latest)
        event = self._event("disposition", phase, event_time, sourceSignalKey=source_key,
                           disposition=kind, reason=reason, **details)
        self._retain(event)
        proof["disposition"] = {k: v for k, v in event.items() if k not in {"kind", "sourceSignalKey"}}
        proof["disposition"]["kind"] = proof["disposition"].pop("disposition")

    def fill(self, order: Mapping[str, Any], position: Any) -> None:
        key = order.get("sourceSignalKey")
        proof = self.sources.get(key)
        if proof is None:
            return
        event = self._event("fill", "entry_fill", position.entry_time, sourceSignalKey=key,
                           quantity=position.quantity, price=position.entry_price,
                           orderIdentity=order_identity(order))
        self._retain(event)
        proof["fillSequence"] = event["sequence"]

    def pending(self, source_key: Any, *, state: str, pending_kind: str, event_time: Any,
                quantity: float, submission_sequence: int | None = None) -> int:
        event = self._event("pending", f"pending_{pending_kind}", event_time,
                           sourceSignalKey=source_key, state=state, pendingKind=pending_kind,
                           quantity=quantity, submissionSequence=submission_sequence)
        self._retain(event)
        return event["sequence"]

    def finish(self) -> None:
        for key, proof in self.sources.items():
            if "disposition" not in proof:
                self.disposition(key, kind="UNREACHED", reason="no_native_account_branch",
                                 phase="ledger_end", event_time=None)
        self.journal.sort(key=lambda row: row["sequence"])
        self.output["coverage"] = {"advanceCount": self._advance_count,
            "advanceDigest": self._advance_hash.hexdigest(),
            "retainedAdvanceCount": sum(row["kind"] == "advance" for row in self.journal),
            "entrySourceCount": len(self.sources), "nonEntrySourceCount": self._non_entry_count}
        self.output["journalDigest"] = evidence_digest(self.journal)
        from .event_rows import ReplayEventRows
        for index, row in enumerate(self._risks):
            proof = self.sources.get(row.get("sourceSignalKey"))
            if proof is not None:
                row["accountRuleEvidence"] = copy.deepcopy(proof)
                if isinstance(self._risks, ReplayEventRows):
                    self._risks.replace(index, row)
        for row in self._orders:
            proof = self.sources.get(row.get("sourceSignalKey"))
            if proof is not None:
                row["accountRuleEvidence"] = copy.deepcopy(proof)
