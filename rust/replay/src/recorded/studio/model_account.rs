//! Reconstruct the legacy account attestation from native execution facts.

use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

use super::{ModelReport, ReportInput, ReportReplay, Trade, take_fields, utc_clock};
use super::super::{Bar, EXPLICIT_END, account::{Clock, date}, ml_projection::{hash, canonical_json}};

const VERSION: &str = "simulation-account-rule-evidence.v1";

struct Recorder {
    sequence: usize,
    observed: usize,
    advance_hash: Sha256,
    sources: BTreeMap<String, Value>,
    source_order: Vec<String>,
    journal: BTreeMap<usize, Value>,
    latest: Option<Value>,
    bar_observation: Option<Value>,
    cash: f64,
    session: Option<i64>,
    session_start_balance: f64,
    previous_state: Option<(i64, f64, f64)>,
}

impl Recorder {
    fn event(&mut self, mut row: Value) -> Value {
        self.sequence += 1;
        row["sequence"] = json!(self.sequence);
        row
    }

    fn retain(&mut self, row: Value) {
        self.journal.insert(row["sequence"].as_u64().expect("account observation sequence") as usize, row);
    }

    fn retain_latest(&mut self) {
        if let Some(row) = self.bar_observation.clone() { self.retain(row); }
        if let Some(row) = self.latest.clone() { self.retain(row); }
    }

    fn proof(&mut self, key: &str) -> &mut Value {
        self.sources.get_mut(key).expect("eligible legacy account source")
    }

    fn begin_session(&mut self, day: i64) {
        if self.session != Some(day) {
            self.session = Some(day);
            self.session_start_balance = self.cash;
        }
    }

    fn advance(&mut self, bar: Bar, time: i64, position: Option<&Value>, trade: Option<&Value>) -> Result<()> {
        let clock = Clock::new(bar);
        self.begin_session(clock.day);
        let key = position.and_then(|position| position["sourceSignalKey"].as_str());
        let first = key.is_some_and(|key| self.sources.get(key).is_some_and(|proof|
            proof.get("fillSequence").is_some() && proof.get("firstPostFillSequence").is_none())) && trade.is_none();
        let phase = if trade.is_some() { "realized_settlement" } else if first { "post_fill_account_observation" }
            else { "bar_account_observation" };
        let equity = if trade.is_none() && let Some(position) = position {
            let entry = number(position, "entryPrice")?;
            let quantity = number(position, "quantity")?;
            let point_value = number(position, "pointValue")?;
            let movement = if position["side"] == "LONG" {bar.low - entry} else {entry - bar.high};
            self.cash + movement * quantity * point_value
        } else { self.cash };
        let mut bar_clock = json!({"timestamp":utc_clock(bar.start).replace('T', " ")});
        if bar.source_flags & EXPLICIT_END != 0 {
            bar_clock["end"] = json!(utc_clock(bar.end).replace('T', " "));
        }
        let mut row = self.event(json!({"kind":"advance","phase":phase,"eventTime":utc_clock(time),
            "timestamp":utc_clock(bar.start),"sessionDate":date(clock.day),"sessionStartBalance":self.session_start_balance,
            "equity":equity,"balance":self.cash,"effectiveDailyLossAmount":null,"equityFloor":null,
            "hardBreach":false,"sessionLocked":false,"newHardBreach":false,"newSessionLock":false,"action":"allow",
            "sourceSignalKey":key,"position":position,"barClock":bar_clock}));
        if let Some(trade) = trade {
            row["settledTradeId"] = trade["tradeId"].clone();
            row["settledPnl"] = trade["pnl"].clone();
            row["settledQuantity"] = trade["quantity"].clone();
        }
        let state = Some((clock.day, self.session_start_balance, self.cash));
        if self.previous_state != state || first || trade.is_some() {
            self.retain(row.clone());
        }
        self.previous_state = state;
        self.latest = Some(row.clone());
        if trade.is_none() {
            self.bar_observation = Some(row.clone());
        }
        if first {
            self.proof(key.expect("first post fill has source"))["firstPostFillSequence"] = row["sequence"].clone();
        }
        self.observed += 1;
        self.advance_hash.update(canonical_json(&row)?.as_bytes());
        self.advance_hash.update(b"\n");
        Ok(())
    }

    fn disposition(&mut self, key: &str, phase: &str, time: Option<i64>, kind: &str, reason: &str,
                   details: Value) {
        self.retain_latest();
        let mut row = self.event(json!({"kind":"disposition","phase":phase,"eventTime":time.map(utc_clock),
            "sourceSignalKey":key,"disposition":kind,"reason":reason}));
        row.as_object_mut().expect("disposition event object").extend(details.as_object().into_iter().flatten()
            .map(|(key, value)| (key.clone(), value.clone())));
        let mut proof = row.as_object().expect("disposition event object").clone();
        proof.remove("kind");
        proof.remove("sourceSignalKey");
        proof.remove("disposition");
        proof.insert("kind".to_owned(), json!(kind));
        self.proof(key)["disposition"] = Value::Object(proof);
        self.retain(row);
    }

    fn admit(&mut self, key: &str, time: i64) {
        self.retain_latest();
        let bar = self.bar_observation.as_ref().map(|row| &row["sequence"]);
        let state = self.latest.as_ref().map(|row| &row["sequence"]);
        let row = self.event(json!({"kind":"admission","phase":"account_entry_gate","eventTime":utc_clock(time),
            "sourceSignalKey":key,"allowed":true,"barObservationSequence":bar,"stateSequence":state}));
        self.proof(key)["admission"] = take_fields(&row, &["phase", "eventTime", "sequence", "allowed",
            "barObservationSequence", "stateSequence"]);
        self.retain(row);
        self.disposition(key, "account_entry_gate", Some(time), "ADMITTED", "account_gate_allowed", Value::Null);
    }

    fn pending(&mut self, key: &str, kind: &str, state: &str, time: i64, quantity: f64, submitted: Option<usize>) -> usize {
        let row = self.event(json!({"kind":"pending","phase":format!("pending_{kind}"),"eventTime":utc_clock(time),
            "sourceSignalKey":key,"pendingKind":kind,"quantity":quantity,"state":state,"submissionSequence":submitted}));
        self.retain(row);
        self.sequence
    }

    fn fill(&mut self, key: &str, time: i64, quantity: f64, price: f64) {
        let identity = self.proof(key)["orderIdentity"].clone();
        let row = self.event(json!({"kind":"fill","phase":"entry_fill","eventTime":utc_clock(time),
            "sourceSignalKey":key,"quantity":quantity,"price":price,"orderIdentity":identity}));
        self.proof(key)["fillSequence"] = row["sequence"].clone();
        self.retain(row);
    }

    fn finish(mut self, configuration: &Value, non_entry: usize) -> Result<Value> {
        let unclassified = std::mem::take(&mut self.source_order);
        let unclassified = unclassified.into_iter().filter(|key|
            self.sources[key].get("disposition").is_none()).collect::<Vec<_>>();
        for key in unclassified {
            self.disposition(&key, "ledger_end", None, "UNREACHED", "no_native_account_branch", Value::Null);
        }
        let sources = self.sources;
        let journal: Vec<_> = self.journal.into_values().collect();
        let advances = journal.iter().filter(|row| row["kind"] == "advance").count();
        Ok(json!({"schemaVersion":VERSION,"source":"native_account_rule_state","scope":"ACCOUNT_DECISION_ATTESTATION",
            "configuration":configuration,"configurationDigest":hash(configuration)?,"sources":sources,
            "capturePolicy":"all_state_changes_settlements_source_decisions_and_first_post_fill",
            "journalDigest":hash(&json!(journal))?,"journal":journal,"coverage":{
                "advanceCount":self.observed,"advanceDigest":format!("{:x}", self.advance_hash.finalize()),
                "retainedAdvanceCount":advances,"entrySourceCount":sources.len(),"nonEntrySourceCount":non_entry,
            }}))
    }
}

fn number(row: &Value, key: &str) -> Result<f64> {
    row[key].as_f64().ok_or_else(|| invalid(format!("legacy account numerical field missing: {key}")))
}

pub(super) fn render(input: &ReportInput, model: &ModelReport, trades: &[Trade<'_>], rows: &[Value]) -> Result<Option<Value>> {
    let ReportReplay::SingleClock(facts) = &input.replay else { return Ok(None) };
    let Some(configuration) = &facts.account_configuration else { return Ok(None) };
    let request = input.spec.request.as_ref().expect("model report request");
    let fill_model = request["execution"]["fillModel"].as_str().unwrap_or_default();
    let at_close = fill_model == "bar_close";
    if !matches!(fill_model, "next_bar_open" | "bar_close") || configuration["rules"] != json!([])
        || !configuration["effectiveDailyLossAmount"].is_null()
        || input.facts.execution.entries.len() != trades.len()
        || trades.iter().any(|trade| trade.fill.quantity != trade.row["quantity"].as_f64().unwrap_or_default())
    {
        return Ok(None);
    }
    let mut recorder = Recorder {sequence:0, observed:0, advance_hash:Sha256::new(),
        sources:BTreeMap::new(), source_order:Vec::new(), journal:BTreeMap::new(), latest:None, bar_observation:None,
        cash:input.spec.initial_cash, session:None, session_start_balance:input.spec.initial_cash, previous_state:None};
    let digest = hash(configuration)?;
    let (risks, orders) = model.pre_execution.as_ref().map_or((&model.risk_events, &model.orders), |(risks, orders)| (risks, orders));
    let mut non_entry = 0;
    for risk in risks {
        if !matches!(risk["side"].as_str(), Some("BUY" | "SELL")) {
            non_entry += 1;
            continue;
        }
        let key = risk["sourceSignalKey"].as_str().ok_or_else(|| invalid("legacy account source missing"))?;
        if !recorder.sources.contains_key(key) {
            recorder.source_order.push(key.to_owned());
            recorder.sources.insert(key.to_owned(), json!({"schemaVersion":VERSION,"sourceSignalKey":key,
                "configurationDigest":digest,"orderIdentity":null}));
        }
    }
    let orders = orders["events"].as_array().ok_or_else(|| invalid("legacy account orders missing"))?;
    for order in orders {
        let key = order["sourceSignalKey"].as_str().ok_or_else(|| invalid("legacy order source missing"))?;
        recorder.proof(key)["orderIdentity"] = take_fields(order, &["sourceSignalKey", "timestamp", "symbol", "side"]);
    }
    for risk in risks {
        if matches!(risk["side"].as_str(), Some("BUY" | "SELL")) && risk["decision"] == "block" {
            let key = field(risk, "sourceSignalKey")?;
            let time = timestamp(risk)?;
            let rules: Vec<_> = risk["ruleResults"].as_array().into_iter().flatten()
                .filter(|rule| rule["decision"] == "block").map(|rule| &rule["ruleId"]).collect();
            recorder.disposition(key, "risk_policy", Some(time), "SHORT_CIRCUITED", "risk_blocked",
                json!({"blockingRuleIds":rules}));
        }
    }
    for order in orders {
        if order["status"] != "simulated" {
            recorder.disposition(field(order, "sourceSignalKey")?, "order_estimation", Some(timestamp(order)?),
                "SHORT_CIRCUITED", "order_rejected", Value::Null);
        }
    }

    let scored = model.bars.partition_point(|bar| bar.start < input.spec.start);
    let bars = &model.bars[scored..];
    let mut entry_at = BTreeMap::new();
    let mut exit_at = BTreeMap::new();
    let mut submissions = BTreeMap::new();
    let mut orders_at = BTreeMap::new();
    for (trade, row) in trades.iter().zip(rows) {
        let decision_index = trade.source.index;
        let fill_index = trade.fill.index;
        let exit_index = fill_index + trade.exit.holding_bars - 1;
        if fill_index >= bars.len() || exit_index >= bars.len() || exit_index < fill_index {
            return Err(invalid("legacy account fill or settlement outside observed bars"));
        }
        if entry_at.insert(fill_index, (trade, row)).is_some() || exit_at.insert(exit_index, (trade, row)).is_some()
            || submissions.insert(decision_index, (trade, row)).is_some()
        {
            return Ok(None);
        }
    }
    for order in orders {
        if orders_at.insert(timestamp(order)?, order).is_some() { return Ok(None); }
    }
    let blocked = model.execution_risks.iter().filter(|risk|risk["decision"] == "block")
        .filter_map(|risk|risk["sourceSignalKey"].as_str()).collect::<BTreeSet<_>>();
    let mut active = None;
    let mut entry_submission = None;
    let mut exit_submission = None;
    let mut filled_keys = BTreeSet::new();
    for (index, &bar) in bars.iter().enumerate() {
        recorder.begin_session(Clock::new(bar).day);
        if exit_at.get(&index).is_some_and(|(trade, _)| trade.exit.time == bar.start) {
            let (trade, row) = exit_at[&index];
            let Some(position) = active.take() else { return Ok(None) };
            recorder.cash = trade.exit.cash;
            recorder.advance(bar, trade.exit.time, Some(&position), Some(row))?;
        }
        if active.is_none() && let Some((key, quantity, submitted)) = exit_submission.take() {
            recorder.pending(key, "exit", "FILLED", bar.start, quantity, Some(submitted));
        }
        if !at_close && let Some(&(trade, row)) = entry_at.get(&index) {
            if active.is_some() || !filled_keys.insert(trade.source.key.as_str()) { return Ok(None); }
            active = Some(apply_fill(&mut recorder, trade, row));
            recorder.pending(&trade.source.key, "entry", "FILLED", trade.fill.time, trade.fill.quantity, entry_submission.take());
        }
        recorder.advance(bar, bar.end, active.as_ref(), None)?;

        if let Some(&(trade, row)) = exit_at.get(&index.saturating_add(1)) {
            if row.get("exitEngineDecision").is_some() && trade.exit.time == bars[index+1].start {
                let key = trade.source.key.as_str();
                let quantity = trade.fill.quantity;
                let submitted = recorder.pending(key, "exit", "SUBMITTED", bar.end, quantity, None);
                exit_submission = Some((key, quantity, submitted));
            }
        }

        if let Some(&(trade, row)) = exit_at.get(&index)
            && trade.exit.time != bar.start
        {
            let Some(position) = active.take() else { return Ok(None) };
            if trade.row["supersededPendingExit"] == true {
                let key = trade.source.key.as_str();
                let quantity = trade.fill.quantity;
                let submitted = recorder.pending(key, "exit", "SUBMITTED", bar.end, quantity, None);
                exit_submission = Some((key, quantity, submitted));
            }
            recorder.cash = trade.exit.cash;
            recorder.advance(bar, trade.exit.time, Some(&position), Some(row))?;
        }

        if let Some(&(trade, row)) = submissions.get(&index) {
            let key = trade.source.key.as_str();
            recorder.admit(key, bar.end);
            if at_close {
                if active.is_some() || !filled_keys.insert(key) || entry_at.get(&index).is_none_or(|(fill, _)|fill.source.key != key) {
                    return Ok(None);
                }
                active = Some(apply_fill(&mut recorder, trade, row));
            } else {
                entry_submission = Some(recorder.pending(key, "entry", "SUBMITTED", bar.end, trade.fill.quantity, None));
            }
        } else if let Some(order) = orders_at.get(&bar.start) {
            let key = order["sourceSignalKey"].as_str().expect("validated order identity");
            if let Some(&(trade, row)) = exit_at.get(&index)
                && trade.exit.protection.is_some() && trade.exit.time == bar.end {
                recorder.disposition(key, "bar_short_circuit", Some(bar.end), "SHORT_CIRCUITED", "protective_exit_on_bar",
                    json!({"blockingSourceSignalKey":trade.source.key,"blockingTradeId":row["tradeId"],"barTimestamp":utc_clock(bar.start)}));
            } else if !blocked.contains(key) {
                if let Some((blocking_key, _, sequence)) = exit_submission {
                    recorder.disposition(key, "entry_admission", Some(bar.end), "SHORT_CIRCUITED", "pending_order",
                        json!({"blockingSourceSignalKey":blocking_key,"pendingSequence":sequence}));
                } else if let Some(position) = &active {
                    recorder.disposition(key, "entry_admission", Some(bar.end), "SHORT_CIRCUITED", "position_already_open",
                        json!({"blockingSourceSignalKey":position["sourceSignalKey"]}));
                }
            }
        }
    }
    if active.is_some() || entry_submission.is_some() || exit_submission.is_some() { return Ok(None); }
    Ok(Some(recorder.finish(configuration, non_entry)?))
}

fn apply_fill(recorder: &mut Recorder, trade: &Trade<'_>, row: &Value) -> Value {
    let key = trade.source.key.as_str();
    recorder.fill(key, trade.fill.time, trade.fill.quantity, trade.fill.price);
    json!({"sourceSignalKey":key,"entryPrice":trade.fill.price,"quantity":trade.fill.quantity,
        "pointValue":row["pointValue"],"side":trade.fill.side.position()})
}

fn field<'a>(row: &'a Value, key: &str) -> Result<&'a str> {
    row[key].as_str().ok_or_else(|| invalid(format!("legacy account field missing: {key}")))
}

fn timestamp(row: &Value) -> Result<i64> {
    Ok(chrono::DateTime::parse_from_rfc3339(field(row, "timestamp")?)?.timestamp())
}

pub(super) fn causal(report: &Value, model: &ModelReport, account: &Value, trades: &[Value]) -> Result<Option<Value>> {
    if report["causalEvidence"]["status"] != "PASS" || report["executionLedgerEvidence"]["status"] != "PASS"
        || model.risk_events.is_empty()
    {
        return Ok(None);
    }
    let proofs = account["sources"].as_object().ok_or_else(|| invalid("legacy account source proofs missing"))?;
    let orders = model.orders["events"].as_array().ok_or_else(|| invalid("legacy account orders missing"))?;
    let mut risks = BTreeMap::new();
    let mut non_entry = 0;
    let mut blocked = 0;
    let mut vetted_holds = Vec::new();
    let mut accepted_holds = Vec::new();
    let mut unevaluated_entries = Vec::new();
    for risk in &model.risk_events {
        let key = field(risk, "sourceSignalKey")?;
        let order_identity = take_fields(risk, &["sourceSignalKey", "timestamp", "symbol", "side"]);
        let mut signal_identity = take_fields(&risk["signal"], &["sourceSignalKey", "timestamp", "symbol", "side"]);
        if let Some(action) = risk["signal"]["action"].as_str() {
            signal_identity["side"] = json!(action);
        }
        if order_identity != signal_identity || risks.insert(key, order_identity).is_some()
        {
            return Ok(None);
        }
        let decision = field(risk, "decision")?;
        if !matches!(decision, "allow" | "block" | "degrade") { return Ok(None); }
        blocked += usize::from(decision == "block");
        match risk["side"].as_str() {
            Some("BUY" | "SELL") if proofs.contains_key(key) => {
                if risk["ruleResults"].as_array().is_none_or(Vec::is_empty) {
                    unevaluated_entries.push(key);
                }
            }
            Some("EXIT_LONG" | "EXIT_SHORT") if !proofs.contains_key(key) => non_entry += 1,
            Some("HOLD") if risk["signal"]["modelDecision"]["action"] == "VETO" && !proofs.contains_key(key) => {
                vetted_holds.push(key);
                if decision != "block" { accepted_holds.push(key); }
            }
            _ => return Ok(None),
        }
    }
    let mut seen_orders = BTreeSet::new();
    let (mut fills, mut not_admitted, mut rejected) = (0, 0, 0);
    let mut filled = BTreeSet::new();
    for order in orders {
        let key = field(order, "sourceSignalKey")?;
        let Some(proof) = proofs.get(key) else { return Ok(None) };
        if !seen_orders.insert(key) || risks.get(key) != Some(&proof["orderIdentity"])
            || proof["orderIdentity"] != take_fields(order, &["sourceSignalKey", "timestamp", "symbol", "side"])
        {
            return Ok(None);
        }
        match (order["status"].as_str(), proof["disposition"]["kind"].as_str(), proof.get("fillSequence")) {
            (Some("simulated"),Some("ADMITTED"),Some(sequence))
                if proof["firstPostFillSequence"].as_u64() > sequence.as_u64() => {
                filled.insert(key);
                fills += 1;
            }
            (Some("simulated"),Some("SHORT_CIRCUITED"),None) => not_admitted += 1,
            (Some(status),Some("SHORT_CIRCUITED"),None) if status.starts_with("rejected") => rejected += 1,
            _ => return Ok(None),
        }
    }
    let mut trade_ids = BTreeSet::new();
    for trade in trades {
        let key = field(&trade["entryOrder"], "sourceSignalKey")?;
        if !filled.remove(key) || !trade_ids.insert(field(trade, "tradeId")?)
            || trade["entryOrder"]["historicalExecution"]["quantity"] != trade["quantity"]
            || trade["entryOrder"]["historicalExecution"]["timestamp"] != trade["entryTime"]
            || trade["entryOrder"]["historicalExecution"]["price"] != trade["entryPrice"]
        {
            return Ok(None);
        }
    }
    if !filled.is_empty() || risks.len() != orders.len() + non_entry + blocked + accepted_holds.len() {
        return Ok(None);
    }
    let checks = json!({"completeEventPopulation":true,"uniqueSourceOccurrences":true,"riskSourceCoverage":vetted_holds.is_empty(),
        "riskDecisionsSupported":unevaluated_entries.is_empty(),"orderSourceCoverage":accepted_holds.is_empty(),
        "admissionClassified":true,"tradeSourceCoverage":true,
        "uniqueTradeEvents":true,"filledEntryConservation":true,"entryIdentityMatches":true,"tradeChronology":true,
        "tradeEconomics":true,"accountRuleEvidence":true});
    let missing_count = vetted_holds.len() + accepted_holds.len() + unevaluated_entries.len();
    let missing = vetted_holds.iter().map(|key|format!("riskSourceCoverage:{key}:unsupported_source_action"))
        .chain(accepted_holds.iter().map(|key|format!("orderSourceCoverage:{key}:missing_entry_disposition")))
        .chain(unevaluated_entries.iter().map(|key|format!("riskDecisionsSupported:{key}:missing_evaluated_risk_rules")))
        .take(50).collect::<Vec<_>>();
    let issue_counts = if missing_count == 0 { json!({}) } else { json!({"missing":missing_count}) };
    Ok(Some(json!({"schemaVersion":"simulation-causal-evidence.v2","status":if missing.is_empty() {"PASS"} else {"INSUFFICIENT"},
        "scope":"INTERNAL_SIMULATION_CAUSAL_ACCOUNTING","source":"native_full_baseline_event_ledgers","crossRunnerParity":false,
        "checks":checks,"counts":{"sourceOccurrences":risks.len(),"riskEvents":model.risk_events.len(),
            "orderEvents":orders.len(),"tradeEvents":trades.len(),"riskBlocked":blocked,"nonEntrySignals":non_entry,
            "filledEntries":fills,"notAdmitted":not_admitted,"notFilled":0,"rejectedOrders":rejected},
        "missing":missing,"reasons":[],"issueCounts":issue_counts,"accountRuleEvidence":{"schemaVersion":VERSION,
            "status":"PASS","scope":"ACCOUNT_DECISION_ATTESTATION","crossRunnerParity":false,
            "deferredRuleCount":0,"dischargedRuleCount":0,"retainedObservationCount":0,"missing":[],"reasons":[]}})))
}
