use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{
    ReportInput, ReportReplay, Sources, Trade, decorate, digest, take_fields, utc_clock,
};
use crate::{Result, invalid, recorded::{account::{Step, date}, ledger::Entry, portfolio::account_risk::{Action, Rules, State},
    single_clock::lifecycle::{cooldown_remaining, time_window_metrics}}};

const VERSION: &str = "simulation-account-rule-evidence.v2";
const SCOPE: &str = "SHARED_REPLAY_ACCOUNT_DECISIONS";

fn require(test: bool, message: &'static str) -> Result<()> {
    if test { Ok(()) } else { Err(invalid(message)) }
}

fn event(sequence: usize, kind: &str, phase: &str, at: String, fields: Value) -> Value {
    decorate(
        &json!({"sequence":sequence,"kind":kind,"phase":phase,"eventTime":at}),
        fields,
    )
}

fn disposition(row: &Value) -> Value {
    let mut proof = row.clone();
    let object = proof.as_object_mut().expect("disposition event");
    object.remove("sourceSignalKey");
    let kind = object.remove("disposition").expect("disposition kind");
    object.insert("kind".into(), kind);
    proof
}

fn pending(
    sequence: usize,
    at: String,
    key: &str,
    state: &str,
    submission: Option<usize>,
    quantity: Value,
) -> Value {
    event(
        sequence,
        "pending",
        "pending_entry",
        at,
        json!({"sourceSignalKey":key,"state":state,
        "pendingKind":"entry","quantity":quantity,"submissionSequence":submission}),
    )
}

fn configuration(cash: f64, timeframe: &Value, risk: Option<&Value>) -> Value {
    let rulebook = risk.cloned().unwrap_or_else(|| json!({"schemaVersion":"strategy-risk-runtime.v3","enabled":true,
        "rules":{"preEntry":[],"order":[],"pendingOrder":[],"position":[],"account":[],"global":[]}}));
    let hash = digest(&rulebook);
    json!({"initialCash":cash,"maxDailyLossFraction":null,"derivedDailyLossAmount":null,"effectiveDailyLossAmount":null,
        "sessionTimezone":"America/Chicago","sessionReopenTime":"17:00","riskSpec":rulebook,"riskSpecDigest":hash,"currency":null,
        "currencySource":"unspecified","replayTimeframe":timeframe,"preFoldRiskSpec":rulebook,"preFoldRiskSpecDigest":hash,
        "preFoldDailyLossLimits":[],"rules":[]})
}

pub(super) struct Audit {
    pub account: Value,
    pub causal: Value,
    pub checked: usize,
    pub not_filled: usize,
    pub geometry_rejected: usize,
    pub portfolio_cancellations: usize,
    pub risk_block_reasons: BTreeMap<(String, String), usize>,
    pub risk_input_errors: usize,
    pub risk_supported: bool,
    pub verified_blocks: BTreeMap<&'static str, usize>,
    pub preview_totals: [f64; 3],
    pub orders: Option<Vec<Value>>,
}

fn missing_risk_input(record: &Value) -> bool {
    let result = &record["result"];
    matches!(result["reasonCode"].as_str(), Some("DAILY_ENTRY_TIME_UNAVAILABLE" | "POSITION_SESSION_MISSING"))
        || matches!(result["reason"].as_str(), Some(
            "realized-loss cooldown cannot be evaluated without a current timestamp"
            | "daily trade limit requires a valid signal timestamp"
            | "required stop reference or entry price is missing"
            | "loss streak gate requires streak input that is unavailable"
            | "event blackout requires context that is unavailable"
            | "market data timestamp is required but unavailable"
            | "max notional could not be evaluated: missing entry price"
            | "max risk per trade could not be evaluated: missing stop distance inputs"
            | "slippage guard requires estimate that is unavailable"
            | "stale quote reject requires quote timestamp that is unavailable"
            | "daily max loss requires PnL input that is unavailable"
        ))
        || result["type"] == "time_window_gate"
            && matches!(result["metrics"]["reason"].as_str(), Some("missingTimestamp" | "invalidTimezone"))
}

#[derive(Clone, Copy)]
struct Fill<'a> {
    key: &'a str,
    entry: &'a Entry,
}

impl Fill<'_> {
    fn position(self, quantity: f64, point_value: f64) -> Value {
        json!({"sourceSignalKey":self.key,"side":self.entry.side.position(),"quantity":quantity,
            "entryPrice":self.entry.price,"pointValue":point_value})
    }
}

impl Audit {
    pub fn build(
        input: &ReportInput,
        sources: &Sources,
        trades: &[Trade<'_>],
        request: &Value,
        execution: &Value,
        capture_orders: bool,
    ) -> Result<Self> {
        let receipt = input.facts.account.as_ref().ok_or_else(|| invalid("missing account receipt"))?;
        let bars = input.facts.execution.bars;
        let daily_clock = request["execution"]["dailyExecutionClock"].is_object();
        let geometry = &request["execution"]["strategyEntryGeometry"];
        let closed_entry_clock = geometry["matchingTimeframe"] == "1m" || geometry["openingRangeProtection"].is_object();
        let decision_delay = if daily_clock || closed_entry_clock { 0 } else { input.spec.primary_bar_seconds };
        let final_decision = input.facts.execution.last_bar + if daily_clock { 0 } else { input.spec.primary_bar_seconds };
        let capacity = !request["execution"]["entryCapacitySpec"].is_null();
        let matched_fills = if geometry["matchingTimeframe"] == "1m" { input.facts.execution.entries.len() } else { 0 };
        require(receipt.advance_count == 2 * bars + matched_fills || capacity && receipt.advance_count >= 2 * bars,
            "account observations fail bar coverage")?;
        let (risk_spec, non_entry, account_config) = match &input.replay {
            ReportReplay::MarketMomentum { .. } => (None, 0, None),
            ReportReplay::SingleClock(report) => (report.risk_spec.as_ref(), report.signals.exits + report.signals.unclassified, report.account_configuration.as_ref()),
        };
        let (source_fee_per_side, source_open) = match &input.replay {
            ReportReplay::SingleClock(report) if report.source_accounting.is_some() => {
                require(report.open_entries.len() <= 1, "source replay has multiple terminal positions")?;
                (Some(input.spec.round_trip_fee * 0.5), report.open_entries.first())
            }
            _ => (None, None),
        };
        let mut config = account_config.cloned().unwrap_or_else(|| configuration(input.spec.initial_cash, &request["timeframe"], risk_spec));
        if capacity { config["entryCapacitySpec"] = request["execution"]["entryCapacitySpec"].clone(); }
        require(config["riskSpecDigest"] == digest(&config["riskSpec"])
            && config["preFoldRiskSpecDigest"] == digest(&config["preFoldRiskSpec"]), "invalid frozen account rule digest")?;
        let rules = Rules::from_effective(&config["riskSpec"], input.spec.initial_cash)?;
        let mut account_state = rules.as_ref().map(|rules| State::new(rules, input.spec.initial_cash));
        let config_digest = digest(&config);
        let mut proofs = BTreeMap::new();
        let mut source_stream = Sha256::new();
        for (&(time, _), source) in sources {
            let identity = json!({"sourceSignalKey":source.key,"timestamp":utc_clock(time),"symbol":input.spec.symbol(),"side":source.signal["action"]});
            source_stream.update(source.key.as_bytes());
            require(proofs.insert(source.key.as_str(), json!({"schemaVersion":VERSION,"sourceSignalKey":source.key,
                "sourceIdentity":identity,"configurationDigest":config_digest,"orderIdentity":null})).is_none(),"duplicate source occurrence")?;
        }
        let fills: BTreeMap<_, _> = input.facts.execution.entries.iter().map(|entry| {
            let source = sources.get(&(entry.source, entry.source_occurrence))
                .ok_or_else(|| invalid("account fill has no source"))?;
            let key = source.key.as_str();
            Ok::<_, Box<dyn std::error::Error>>((key, Fill { key, entry }))
        }).collect::<Result<_>>()?;
        let terminal_source = source_open.map(|entry| sources.get(&(entry.source, entry.occurrence))
            .ok_or_else(|| invalid("terminal source position has no admitted source"))).transpose()?;
        let settled_or_terminal: BTreeSet<_> = trades.iter().map(|trade|trade.source.key.as_str())
            .chain(terminal_source.map(|source|source.key.as_str())).collect();
        let mut settlements = trades.iter();
        let mut journal = Vec::new();
        let mut risk_block_reasons = BTreeMap::new();
        let mut risk_input_errors = 0;
        let mut risk_supported = true;
        let mut verified_checks = BTreeMap::new();
        let mut verified_rules = BTreeSet::new();
        let mut verified_blocks = BTreeMap::new();
        let mut filled_entries = Vec::new();
        let mut fill_counts = BTreeMap::<i64, usize>::new();
        let mut last_risk_fill_prefix = 0;
        let (mut sequence, mut checked, mut blocked, mut advances) = (0, 0, 0, 0);
        let mut prior_observation: Option<&Value> = None;
        let mut pending_entry: Option<(&str, usize)> = None;
        let mut active: Option<(Fill<'_>, f64)> = None;
        let mut portfolio_lots = Vec::<(Fill<'_>,f64)>::new();
        let mut portfolio_pending = BTreeMap::<&str,usize>::new();
        let requested_size=request["execution"]["researchQuantity"]["fixed"].as_f64().unwrap_or(1.0);
        let submitted_quantity=json!(requested_size);
        let mut portfolio_cancellations = 0;
        let mut cash = input.spec.initial_cash;
        let mut orders = capture_orders.then(Vec::new);
        let mut preview_totals = [0.0; 3];
        let default_preview_quantity = execution["defaultQuantity"].as_f64().unwrap_or(input.spec.quantity);
        let mut last_loss = None;
        let mut session = "";
        let mut session_balance = input.spec.initial_cash;
        let mut settled = BTreeSet::new();
        let mut settled_at_entry = BTreeSet::new();
        let mut unfilled = BTreeSet::new();
        let mut geometry_rejected = 0;
        let mut missing_account_evidence = Vec::new();
        let mut inconsistent_admissions = Vec::new();
        let mut paired_orders = BTreeSet::new();
        let mut paired_fills = 0;
        let mut paired_rejections = 0;
        let mut undisposed_sources = BTreeSet::new();
        for (before, step) in &receipt.steps {
            require(
                *before >= sequence,
                "account journal sequence is not chronological",
            )?;
            sequence = *before;
            match step {
                Step::Advance { row } => {
                    sequence += 1;
                    require(
                        row["sequence"] == sequence && row["balance"] == cash,
                        "invalid retained account advance",
                    )?;
                    let day = row["sessionDate"]
                        .as_str()
                        .ok_or_else(|| invalid("missing account session"))?;
                    if session != day {
                        session = day;
                        session_balance = prior_observation.and_then(|prior| prior["balance"].as_f64())
                            .unwrap_or(input.spec.initial_cash);
                    }
                    if let Some(state) = &mut account_state {
                        let session_day = chrono::NaiveDate::parse_from_str(day, "%Y-%m-%d")?
                            .and_hms_opt(0, 0, 0).expect("midnight").and_utc().timestamp().div_euclid(86_400);
                        let equity = row["equity"].as_f64().filter(|value| value.is_finite())
                            .ok_or_else(|| invalid("invalid account equity observation"))?;
                        let transition = state.advance(session_day, equity, cash);
                        require(row["sessionStartBalance"] == state.session_start_balance()
                            && row["hardBreach"] == state.halted() && row["sessionLocked"] == state.session_locked()
                            && row["effectiveDailyLossAmount"] == json!(state.session_loss()) && row["equityFloor"] == json!(state.floor())
                            && row["newHardBreach"] == transition.new_hard_breach && row["newSessionLock"] == transition.new_session_lock
                            && row["action"] == state.action().map_or("allow", Action::liquidation), "invalid configured account state transition")?;
                    } else {
                        require(row["sessionStartBalance"] == session_balance && row["hardBreach"] == false
                            && row["sessionLocked"] == false && row["action"] == "allow", "invalid default account state transition")?;
                    }
                    if capacity {
                        let positions: Vec<_> = portfolio_lots.iter().map(|(lot,quantity)|lot.position(*quantity,input.spec.point_value)).collect();
                        require(row["position"].is_null() && row["positions"] == json!(positions), "invalid retained portfolio exposure")?;
                        if portfolio_lots.iter().any(|(lot,_)| !settled_or_terminal.contains(lot.key))
                            && !inconsistent_admissions.iter().any(|reason| reason == "observed_portfolio_population_mismatch") {
                            inconsistent_admissions.push("observed_portfolio_population_mismatch".to_owned());
                        }
                    } else {
                        require(row["position"] == active.map_or(Value::Null, |(lot, quantity)| lot.position(quantity,input.spec.point_value)), "invalid account exposure observation")?;
                        if active.is_some_and(|(lot,_)| !settled_or_terminal.contains(lot.key))
                            && !inconsistent_admissions.iter().any(|reason| reason == "observed_position_source_mismatch") {
                            inconsistent_admissions.push("observed_position_source_mismatch".to_owned());
                        }
                    }
                    if row["phase"] == "post_fill_account_observation" {
                        let keys: Vec<&str> = if capacity {
                            row["postFillSourceSignalKeys"].as_array().ok_or_else(||invalid("missing portfolio post-fill keys"))?
                                .iter().map(|key|key.as_str().ok_or_else(||invalid("malformed portfolio post-fill key"))).collect::<Result<_>>()?
                        } else {
                            let (lot, _) = active.ok_or_else(|| invalid("post-fill advance has no lot"))?;
                            vec![lot.key]
                        };
                        for key in keys {
                            let proof = proofs.get_mut(key).ok_or_else(||invalid("post-fill advance has no proof"))?;
                            require(proof["fillSequence"].as_u64().is_some() && proof["firstPostFillSequence"].is_null(),
                                "duplicate or premature post-fill observation")?;
                            proof["firstPostFillSequence"] = json!(sequence);
                        }
                    }
                    prior_observation = Some(row);
                    journal.push(row.clone());
                    advances += 1;
                }
                Step::CapacitySources { time, sources: occurrences, observation } => {
                    let close = utc_clock(time + decision_delay).replace('T', " ");
                    require(capacity && observation["contractHash"] == digest(&config["entryCapacitySpec"])
                        && prior_observation.is_some_and(|row|row["eventTime"] == close), "invalid retained entry capacity context")?;
                    for occurrence in occurrences {
                        let source = sources.get(&(*time,*occurrence)).ok_or_else(||invalid("missing multilot source"))?;
                        let proof = proofs.get_mut(source.key.as_str()).ok_or_else(||invalid("missing multilot source proof"))?;
                        require(proof["entryCapacityObservation"].is_null(), "duplicate entry capacity observation")?;
                        proof["entryCapacityObservation"] = decorate(observation,json!({"stateSequence":sequence}));
                    }
                }
                Step::Admission { time, occurrence, paired } | Step::RiskBlocked { time, occurrence, paired } => {
                    let allowed = matches!(step, Step::Admission { .. });
                    let source = sources
                        .get(&(*time, *occurrence))
                        .ok_or_else(|| invalid("admission has no source"))?;
                    let key = source.key.as_str();
                    let proof = proofs
                        .get_mut(key)
                        .ok_or_else(|| invalid("admission has no proof"))?;
                    let close = utc_clock(time + decision_delay).replace('T', " ");
                    require(
                        active.is_some() == *paired
                            && pending_entry.is_none()
                            && proof["disposition"].is_null() != *paired
                            && prior_observation.is_some_and(|row| row["eventTime"] == close),
                        "invalid account admission context",
                    )?;
                    last_risk_fill_prefix = filled_entries.len();
                    risk_input_errors += usize::from(source.risk_decisions.iter().any(missing_risk_input));
                    risk_supported &= source.risk_decisions.iter().all(|rule| matches!(rule["result"]["decision"].as_str(),
                        Some("allow" | "allowed" | "block" | "blocked" | "degrade" | "degraded")));
                    proof["riskDecision"] = json!({"allowed":allowed,"rules":source.risk_decisions});
                    proof["riskCheckClock"] = json!({"evaluatedAt":utc_clock(*time),"tradingTimezone":"UTC","journalSequence":sequence});
                    if !allowed {
                        let decision = source.risk_decisions.last().filter(|rule| rule["result"]["decision"] == "block")
                            .ok_or_else(|| invalid("missing native risk rejection"))?;
                        let result = &decision["result"];
                        match result["type"].as_str() {
                            Some(kind @ ("max_notional" | "max_order_quantity" | "max_symbol_position" | "max_open_positions" | "max_risk_per_trade"
                                | "feature_predicate_gate" | "reference_stop_distance_band" | "risk_budget_position_sizing"
                                | "position_limit" | "event_blackout_gate" | "slippage_guard" | "stale_quote_reject"
                                | "limit_price_band" | "cooldown_after_order" | "duplicate_order_guard"
                                | "loss_streak_gate" | "market_data_freshness_gate" | "regime_filter_gate")) => {
                                let reason = result["reason"].as_str().ok_or_else(|| invalid("missing native risk reason"))?;
                                *risk_block_reasons.entry((kind.to_owned(), reason.to_owned())).or_insert(0) += 1;
                            }
                            Some("cooldown_after_realized_loss") => {
                                let rule = config["riskSpec"]["rules"]["preEntry"].as_array()
                                    .and_then(|rules|rules.iter().find(|rule|rule["ruleId"]==decision["ruleId"]))
                                    .ok_or_else(||invalid("realized loss cooldown has no frozen rule"))?;
                                let seconds = rule["params"]["cooldownSeconds"].as_f64()
                                    .ok_or_else(||invalid("missing frozen cooldown duration"))?;
                                let remaining = cooldown_remaining(last_loss,*time,seconds);
                                require(remaining>0.0 && decision["ruleDigest"]==digest(rule)
                                    && result["reason"]=="realized-loss cooldown active" && result["action"]=="BLOCK"
                                    && result["metrics"]==json!({"cooldownSeconds":seconds,"remainingSeconds":remaining,
                                        "lastRealizedLossAt":last_loss.map(utc_clock)}),
                                    "realized loss cooldown does not reconcile with settled trades")?;
                                *verified_blocks.entry("cooldown_after_realized_loss").or_insert(0) += 1;
                            }
                            Some(kind @ ("daily_trade_limit" | "time_window_gate")) => {
                                let rules = config["riskSpec"]["rules"]["preEntry"].as_array()
                                    .ok_or_else(|| invalid("missing frozen pre-entry rules"))?;
                                let rule = rules.iter().find(|rule| rule["ruleId"] == result["ruleId"] && rule["enabled"] != false)
                                    .ok_or_else(|| invalid("missing frozen pre-entry rule"))?;
                                let rule_digest = digest(rule);
                                require(result["scope"] == "preEntry" && decision["ruleDigest"] == rule_digest,
                                    "risk rejection differs from frozen rule binding")?;
                                let mut receipt = json!({"status":"VERIFIED","reason":"risk_rule_enforced",
                                    "evaluatedAt":utc_clock(*time),"ruleId":rule["ruleId"],"scope":"preEntry","ruleType":kind,
                                    "decision":"block","ruleDigest":rule_digest,"journalSequence":sequence});
                                if kind == "time_window_gate" {
                                    let (allowed, metrics) = time_window_metrics(&rule["params"], *time)?;
                                    require(!allowed && result["metrics"] == metrics, "trading window rejection differs from frozen rules")?;
                                    receipt["window"] = metrics;
                                    *verified_blocks.entry("time_window_gate").or_insert(0) += 1;
                                } else {
                                    let day = time.div_euclid(86400);
                                    let day_label = date(day);
                                    let count = fill_counts.get(&day).copied().unwrap_or(0);
                                    let limit = rule["params"]["maxTradesPerDay"].as_f64()
                                        .ok_or_else(|| invalid("missing daily fill limit"))?;
                                    require(count as f64 >= limit && result["reasonCode"] == "DAILY_ENTRY_FILL_LIMIT"
                                        && result["metrics"] == json!({"currentTradesForDay":count,"maxTradesPerDay":limit,
                                            "day":day_label,"reservedEntrySlots":0,"countBasis":"CONFIRMED_ENTRY_FILLS"}),
                                        "daily limit rejection differs from confirmed fills")?;
                                    receipt = decorate(&receipt, json!({"tradingDay":day_label,"tradingTimezone":"UTC",
                                        "observedFillCount":count,"confirmedFillCount":count,"maximumEntries":limit,"reservedEntrySlots":0}));
                                    *verified_blocks.entry("daily_trade_limit").or_insert(0) += 1;
                                }
                                verified_checks.insert(key, vec![receipt]);
                                verified_rules.insert(rule_digest);
                            }
                            _ => return Err(invalid("unsupported native risk rejection")),
                        }
                        if *paired {
                            paired_rejections += 1;
                            continue;
                        }
                        sequence += 1;
                        let row = event(sequence,"disposition","shared_entry_policy",close,
                            json!({"sourceSignalKey":key,"disposition":"SHORT_CIRCUITED","reason":"risk_blocked"}));
                        proof["disposition"] = disposition(&row);
                        journal.push(row);
                        continue;
                    }
                    let observation = prior_observation.and_then(|row| row["sequence"].as_u64())
                        .ok_or_else(|| invalid("admission observation has no sequence"))?;
                    let quantity = source.signal["quantity"].as_f64().filter(|quantity|*quantity>0.0)
                        .unwrap_or(default_preview_quantity);
                    let preview = super::asset_execution::Estimate::new(
                        quantity, 0.0, 0.0, input.spec.simulation_execution_calibration.as_ref());
                    preview_totals[0] += preview.slippage;
                    preview_totals[1] += preview.loss_probability;
                    preview_totals[2] += preview.fill_probability;
                    if let Some(orders) = &mut orders {
                        orders.push(json!({"sourceSignalKey":key,"timestamp":utc_clock(*time),"symbol":input.spec.symbol(),
                            "side":source.signal["action"],"quantity":quantity,"status":"simulated","experimentId":"baseline",
                            "historicalExecution":{"state":"NOT_FILLED","reason":"historical_lifecycle_not_filled"},
                            "executionPreview":preview.preview()}));
                    }
                    if *paired {
                        // The reference recorder marks the original held-position context before EE admits the reentry.
                        // Its account-audit failure is part of the persisted report, alongside the applied fill.
                        paired_orders.insert(key);
                        inconsistent_admissions.push(format!("{key}:pending_entry_without_account_admission"));
                    } else {
                        sequence += 1;
                        let row = event(
                            sequence,
                            "admission",
                            "account_entry_gate",
                            close.clone(),
                            json!({"sourceSignalKey":key,"allowed":true,
                            "barObservationSequence":observation,"stateSequence":observation}),
                        );
                        proof["admission"] = take_fields(
                            &row,
                            &[
                                "sequence",
                                "phase",
                                "eventTime",
                                "allowed",
                                "barObservationSequence",
                                "stateSequence",
                            ],
                        );
                        journal.push(row);
                        sequence += 1;
                        let row = event(
                            sequence,
                            "disposition",
                            "account_entry_gate",
                            close,
                            json!({"sourceSignalKey":key,"disposition":"ADMITTED","reason":"account_gate_allowed"}),
                        );
                        proof["disposition"] = disposition(&row);
                        journal.push(row);
                    }
                    proof["orderIdentity"] = proof["sourceIdentity"].clone();
                    sequence += 1;
                    if capacity {
                        require(portfolio_pending.insert(key,sequence).is_none(),"duplicate submitted portfolio order")?;
                    } else {
                        pending_entry = Some((key, sequence));
                    }
                    journal.push(pending(
                        sequence,
                        utc_clock(*time).replace('T', " "),
                        key,
                        "SUBMITTED",
                        None,
                        submitted_quantity.clone(),
                    ));
                    checked += 1;
                }
                Step::Blocked { time, occurrence, blocker, after_close_fill } => {
                    let source = sources
                        .get(&(*time, *occurrence))
                        .ok_or_else(|| invalid("blocked source missing"))?;
                    let key = source.key.as_str();
                    let proof = proofs
                        .get_mut(key)
                        .ok_or_else(|| invalid("blocked proof missing"))?;
                    let close = utc_clock(time + decision_delay).replace('T', " ");
                    require(
                        active.is_some_and(|(fill, _)| fill.key == *blocker)
                            && proof["disposition"].is_null()
                            && prior_observation.is_some_and(|row| row["eventTime"] == close),
                        "blocked entry does not have its referenced lot",
                    )?;
                    sequence += 1;
                    let mut row = event(
                        sequence,
                        "disposition",
                        "source_context",
                        close,
                        json!({"sourceSignalKey":key,"disposition":"SHORT_CIRCUITED",
                        "reason":"position_already_open","blockingSourceSignalKey":blocker}),
                    );
                    if *after_close_fill {
                        row["pendingSequence"] = Value::Null;
                    }
                    proof["disposition"] = disposition(&row);
                    journal.push(row);
                    blocked += 1;
                }
                Step::PendingBlocked { time, occurrence } => {
                    let source = sources.get(&(*time, *occurrence))
                        .ok_or_else(|| invalid("pending-blocked source missing"))?;
                    let key = source.key.as_str();
                    let proof = proofs.get_mut(key).ok_or_else(|| invalid("pending-blocked proof missing"))?;
                    let (blocker, submission) = pending_entry.ok_or_else(|| invalid("blocking order missing"))?;
                    let close = utc_clock(time + decision_delay).replace('T', " ");
                    require(
                        active.is_none()
                            && blocker != key
                            && proof["disposition"].is_null()
                            && prior_observation.is_some_and(|row| row["eventTime"] == close),
                        "blocked entry does not have its referenced pending order",
                    )?;
                    sequence += 1;
                    let row = event(sequence, "disposition", "source_context", close, json!({
                        "sourceSignalKey":key, "disposition":"SHORT_CIRCUITED", "reason":"pending_order",
                        "blockingSourceSignalKey":blocker, "pendingSequence":submission,
                    }));
                    proof["disposition"] = disposition(&row);
                    journal.push(row);
                    blocked += 1;
                }
                Step::AccountBlocked { time, occurrence } => {
                    let source = sources.get(&(*time, *occurrence)).ok_or_else(|| invalid("account-blocked source missing"))?;
                    let key = source.key.as_str();
                    let proof = proofs.get_mut(key).ok_or_else(|| invalid("account-blocked proof missing"))?;
                    let close = utc_clock(time + decision_delay).replace('T', " ");
                    let state = prior_observation.filter(|row| row["eventTime"] == close && row["action"] != "allow")
                        .ok_or_else(|| invalid("account block has no restricted observation"))?;
                    require(active.is_none() && pending_entry.is_none() && proof["disposition"].is_null(), "invalid account block")?;
                    sequence += 1;
                    let admission = event(sequence, "admission", "account_entry_gate", close.clone(), json!({
                        "sourceSignalKey":key,"allowed":false,"barObservationSequence":state["sequence"],"stateSequence":state["sequence"]}));
                    proof["admission"] = take_fields(&admission, &["sequence", "phase", "eventTime", "allowed", "barObservationSequence", "stateSequence"]);
                    journal.push(admission);
                    sequence += 1;
                    let row = event(sequence, "disposition", "account_entry_gate", close,
                        json!({"sourceSignalKey":key,"disposition":"BLOCKED","reason":"account_risk_locked"}));
                    proof["disposition"] = disposition(&row);
                    journal.push(row);
                    blocked += 1;
                }
                Step::PolicyBlocked { time, occurrence, reason }
                | Step::CapacityRegate { time, occurrence, reason, .. } => {
                    let source = sources.get(&(*time, *occurrence)).ok_or_else(|| invalid("session-blocked source missing"))?;
                    let key = source.key.as_str();
                    let proof = proofs.get_mut(key).ok_or_else(|| invalid("session-blocked proof missing"))?;
                    let close = utc_clock(time + decision_delay).replace('T', " ");
                    require(active.is_none() && pending_entry.is_none() && proof["disposition"].is_null()
                        && prior_observation.is_some_and(|row| row["eventTime"] == close && (capacity || row["action"] == "allow")),
                        "invalid session entry block")?;
                    sequence += 1;
                    let row = event(sequence, "disposition", "shared_entry_policy", close, json!({
                        "sourceSignalKey":key,"disposition":"SHORT_CIRCUITED","reason":reason}));
                    proof["disposition"] = disposition(&row);
                    journal.push(row);
                    if capacity && matches!(*reason,"CAPACITY_FULL" | "DIRECTION_CONFLICT") {
                        if let Step::CapacityRegate { observation, .. } = step {
                            require(observation["contractHash"] == digest(&config["entryCapacitySpec"]), "invalid capacity recheck")?;
                            proof["entryCapacityObservation"] = decorate(observation,json!({"stateSequence":sequence}));
                        }
                        require(proof["entryCapacityObservation"].is_object(), "missing capacity source block observation")?;
                    } else if !matches!(*reason, "session_entry_blocked" | "market_close_entry_blocked") {
                        missing_account_evidence.push("unsupported_shared_short_circuit".to_owned());
                    }
                    blocked += 1;
                }
                Step::Unadmitted { time, occurrence } => {
                    let key = sources.get(&(*time,*occurrence)).ok_or_else(||invalid("unadmitted source missing"))?.key.as_str();
                    require(undisposed_sources.insert(key),"duplicate unadmitted source")?;
                }
                Step::Fill { time, day, timezone, source_key } => {
                    let lot = *fills
                        .get(source_key.as_str())
                        .ok_or_else(|| invalid("account fill has no native receipt"))?;
                    let key = lot.key;
                    if !settled_or_terminal.contains(key) {
                        missing_account_evidence.push(format!("{key}:missing_account_fill_trade"));
                    }
                    let submission = if capacity { portfolio_pending.remove(key) } else {
                        pending_entry.take().filter(|(owner,_)|*owner == key).map(|(_,sequence)|sequence)
                    }.ok_or_else(||invalid("fill has no pending entry"))?;
                    let quantity = lot.entry.quantity;
                    let exact_boundary = closed_entry_clock && lot.entry.time == lot.entry.source
                        && sources.get(&(lot.entry.source, lot.entry.source_occurrence)).is_some_and(|source| {
                            let metadata = &source.signal["metadata"];
                            metadata["nextBarOpenContract"] == "exact_next_open.v1"
                                && metadata["expectedNextBarOpenEpoch"].as_f64() == Some(lot.entry.time as f64)
                        });
                    require(
                        lot.entry.time == *time
                            && active.is_none()
                            && (lot.entry.time > lot.entry.source || exact_boundary || input.spec.model_report.is_some()
                                && execution["fillModel"] == "bar_close" && lot.entry.time == lot.entry.source)
                            && lot.entry.price > 0.0
                            && quantity > 0.0,
                        "invalid fill identity",
                    )?;
                    let proof = proofs
                        .get_mut(key)
                        .ok_or_else(|| invalid("fill proof missing"))?;
                    require(
                        proof["riskDecision"]["allowed"] == true && proof["fillSequence"].is_null(),
                        "fill has invalid admission proof",
                    )?;
                    if paired_orders.contains(key) {
                        paired_fills += 1;
                        inconsistent_admissions.push(format!("{key}:fill_without_prior_account_admission"));
                    }
                    let at = utc_clock(*time);
                    if let Some(orders) = &mut orders {
                        let order = orders.iter_mut().rev().find(|order| order["sourceSignalKey"]==key)
                            .ok_or_else(||invalid("simulation analysis fill has no captured order"))?;
                        order["historicalExecution"] = json!({"state":"FILLED","quantity":quantity,"timestamp":at,"price":lot.entry.price});
                    }
                    sequence += 1;
                    journal.push(pending(
                        sequence,
                        at.clone(),
                        key,
                        "FILLED",
                        Some(submission),
                        json!(quantity),
                    ));
                    sequence += 1;
                    proof["fillSequence"] = json!(sequence);
                    let identity = &proof["orderIdentity"];
                    journal.push(event(
                        sequence,
                        "fill",
                        "entry_fill",
                        at.replace('T', " "),
                        json!({"sourceSignalKey":key,"quantity":quantity,
                        "price":lot.entry.price,"orderIdentity":identity,"tradingTimezone":timezone}),
                    ));
                    *fill_counts.entry(*day).or_insert(0) += 1;
                    filled_entries.push(json!({"orderId":key,"sourceSignalKey":key,"filledAt":at,
                        "journalSequence":sequence,"tradingDay":date(*day),"tradingTimezone":timezone}));
                    if let Some(fee) = source_fee_per_side { cash -= fee * quantity; }
                    if capacity {
                        portfolio_lots.push((lot,quantity));
                        portfolio_lots.sort_by_key(|(fill,_)|(fill.entry.source,fill.entry.source_occurrence));
                    } else {
                        active = Some((lot, quantity));
                    }
                }
                Step::CapacityCancelled {time,source_key,reason} => {
                    let key = proofs.get_key_value(source_key.as_str()).map(|(&key,_)|key)
                        .ok_or_else(||invalid("missing cancelled portfolio source"))?;
                    let submission = portfolio_pending.remove(key).ok_or_else(||invalid("terminal portfolio order missing submission"))?;
                    require(unfilled.insert(key), "duplicate terminal portfolio order")?;
                    portfolio_cancellations += 1;
                    if let Some(orders) = &mut orders {
                        let order = orders.iter_mut().rev().find(|order|order["sourceSignalKey"]==key)
                            .ok_or_else(||invalid("cancelled portfolio projection missing order"))?;
                        order["historicalExecution"] = json!({"state":"CANCELLED","reason":reason});
                    }
                    sequence += 1;
                    journal.push(pending(sequence,utc_clock(*time).replace('T'," "),key,"CANCELLED",Some(submission),submitted_quantity.clone()));
                }
                Step::EntryExpired { .. } | Step::EntryEndOfWindow | Step::AccountCancelled { .. }
                | Step::EntryNotApplied { .. } | Step::GeometryRejected { .. } | Step::EntryRejected { .. } => {
                    let submission = if capacity {
                        let owner = match step {
                            Step::EntryRejected { source_key, .. } | Step::EntryExpired { source_key, .. }
                            | Step::AccountCancelled { source_key, .. } | Step::EntryNotApplied { source_key, .. }
                            | Step::GeometryRejected { source_key, .. } => source_key.as_str(),
                            _ => return Err(invalid("portfolio terminal entry lacks a source key")),
                        };
                        proofs.get_key_value(owner).and_then(|(&key,_)|portfolio_pending.remove(key).map(|seq|(key,seq)))
                    } else { pending_entry.take() };
                    let (key, submission) = submission.ok_or_else(||invalid("terminal entry is missing its submission"))?;
                    require((capacity || active.is_none()) && unfilled.insert(key), "invalid terminal entry with exposure")?;
                    let (time, state, quantity) = match step {
                        Step::EntryRejected { time, .. } => (utc_clock(*time).replace('T', " "), "REJECTED", submitted_quantity.clone()),
                        Step::EntryExpired { time, .. } => (utc_clock(*time), "EXPIRED", submitted_quantity.clone()),
                        Step::AccountCancelled { time, .. } => (utc_clock(*time).replace('T', " "), "CANCELLED", submitted_quantity.clone()),
                        Step::EntryNotApplied { time, at_close, .. } => {
                            // At the open a market order may touch before the
                            // stop validation rejects the proposed position.
                            if !at_close { missing_account_evidence.push("missing_native_unfilled_disposition".to_owned()); }
                            (utc_clock(*time).replace('T', " "), if *at_close { "REJECTED" } else { "FILLED" }, submitted_quantity.clone())
                        }
                        Step::GeometryRejected { time, reason, geometry, .. } => {
                            geometry_rejected += 1;
                            if let Some(orders) = &mut orders {
                                let order = orders.iter_mut().rev().find(|order| order["sourceSignalKey"] == key)
                                    .ok_or_else(|| invalid("rejected entry geometry has no order projection"))?;
                                order["historicalExecution"] = json!({"state":"REJECTED","reason":reason,"entryGeometry":geometry});
                            }
                            (utc_clock(*time).replace('T', " "), "REJECTED", submitted_quantity.clone())
                        }
                        _ => (utc_clock(if daily_clock { final_decision } else { input.spec.end }), "END_OF_WINDOW", json!(0)),
                    };
                    sequence += 1;
                    journal.push(pending(sequence, time, key, state, Some(submission), quantity));
                }
                Step::Settlement { time } => {
                    let lot = settlements.next().ok_or_else(|| invalid("settlement has no report trade"))?;
                    let key = lot.source.key.as_str();
                    let capacity_index = portfolio_lots.iter().position(|(fill,_)|fill.key == key);
                    let (entry, open_quantity) = capacity_index.map(|index|portfolio_lots[index]).or(active)
                        .ok_or_else(||invalid("settlement has no active lot"))?;
                    if lot.fill.time == *time {
                        settled_at_entry.insert(key);
                        missing_account_evidence.push("missing_first_post_fill_observation".to_owned());
                    }
                    let quantity = lot.row["quantity"].as_f64().filter(|quantity| *quantity > 0.0 && *quantity <= open_quantity)
                        .ok_or_else(|| invalid("settlement exceeds observed account exposure"))?;
                    require(
                        lot.exit.time == *time && entry.entry.time == lot.fill.time && entry.key == key
                            && lot.row["entryOrder"]["filledEntryQuantity"] == lot.fill.quantity
                            && settled.insert(lot.row["tradeId"].as_str().ok_or_else(|| invalid("missing native settlement identity"))?)
                            && lot.fill.time >= input.spec.start
                            && *time <= final_decision,
                        "settlement failed causal identity or chronology",
                    )?;
                    let price_delta = lot.exit.price - lot.fill.price;
                    let mut gross = price_delta * quantity * lot.fill.side.direction() * input.spec.point_value;
                    if let Some(super::super::single_clock::stock_fee::StockFees::Notional {rate, point_value}) = input.spec.stock_fees {
                        let exact = super::super::single_clock::crypto::Settlement::new(lot.fill.price, lot.exit.price, quantity, point_value, rate, lot.fill.side.direction())
                            .ok_or_else(|| invalid("crypto audit settlement exceeds fixed precision"))?;
                        gross = super::super::single_clock::crypto::Settlement::amount(exact.gross);
                    }
                    let expected_fee = input.spec.stock_fees.map_or(input.spec.round_trip_fee * quantity / input.spec.quantity,
                        |fees| fees.settlement(lot.fill.quantity,quantity,lot.fill.price,lot.exit.price));
                    require(
                        lot.exit.price > 0.0
                            && lot.exit.gross == gross
                            && (lot.exit.fee - expected_fee).abs() <= 1e-9
                            && lot.exit.net == gross - lot.exit.fee
                                + lot.row["fundingAmountDecimal"].as_str().and_then(|amount|amount.parse::<f64>().ok()).unwrap_or_default(),
                        "settlement economics do not reconcile",
                    )?;
                    cash += lot.exit.net;
                    if let Some(fee) = source_fee_per_side {
                        let paid = fee * quantity;
                        require(lot.row["entryOrder"]["sourceEntryCommissionPaid"] == paid,
                            "settlement source entry commission does not reconcile")?;
                        cash += paid;
                    }
                    if lot.exit.net < 0.0 { last_loss = Some(*time); }
                    require(
                        cash == lot.exit.cash,
                        "settlement balance does not reconcile",
                    )?;
                    sequence += 1;
                    journal.push(event(sequence,"settlement","realized_settlement",lot.row["exitTime"].as_str().expect("native exit clock").to_owned(),
                        json!({"sourceSignalKey":key,"settledTradeId":lot.row["tradeId"],"settledPnl":lot.exit.net,"settledQuantity":quantity,"balance":cash,"position":lot.position(quantity)})));
                    let remaining = if let Some(spot) = input.spec.crypto_market {
                        spot.remaining(open_quantity, quantity)
                            .ok_or_else(|| invalid("crypto report settlement does not align to its quantity grid"))?
                    } else { open_quantity - quantity };
                    if let Some(index) = capacity_index {
                        if remaining > 0.0 { portfolio_lots[index].1 = remaining; } else { portfolio_lots.remove(index); }
                    } else {
                        active = (remaining > 0.0).then_some((entry, remaining));
                    }
                }
            }
        }
        if let Some(orders)=&mut orders {
            for order in orders {
                let source=order["sourceSignalKey"].as_str().expect("reported native order source");
                order["accountRuleEvidence"]=proofs.get(source)
                    .ok_or_else(||invalid("simulation analysis order has no account proof"))?.clone();
            }
        }
        let risk_blocked = risk_block_reasons.values().sum::<usize>() + verified_blocks.values().sum::<usize>();
        let not_filled = unfilled.len();
        let open_quantities: BTreeMap<_, _> = active.into_iter().chain(portfolio_lots)
            .map(|(lot, quantity)| ((lot.entry.source,lot.entry.source_occurrence),quantity)).collect();
        let terminal: BTreeMap<_, _> = match &input.replay {
            ReportReplay::SingleClock(report) => report.open_entries.iter()
                .map(|entry| ((entry.source,entry.occurrence),entry.quantity)).collect(),
            ReportReplay::MarketMomentum { .. } => BTreeMap::new(),
        };
        require(
            sequence <= receipt.final_sequence
                && pending_entry.is_none()
                && portfolio_pending.is_empty() && open_quantities == terminal
                && settled.len() == trades.len()
                && checked == filled_entries.len() + not_filled
                && blocked + checked + risk_blocked + undisposed_sources.len() == sources.len() + paired_orders.len() + paired_rejections
                && proofs.iter().all(|(&key, proof)| {
                    (!proof["disposition"].is_null() || undisposed_sources.contains(key))
                        && (proof["orderIdentity"].is_null()
                            || unfilled.contains(key)
                            || settled_at_entry.contains(key)
                            || !proof["firstPostFillSequence"].is_null())
                }),
            "incomplete account lifecycle",
        )?;

        let population = json!({"entrySourceCount":sources.len(),"nonEntrySourceCount":non_entry,"sourcePopulation":"ENTRY_CANDIDATES_ONLY"});
        let journal_digest = digest(&json!(journal));
        let mut account = json!({"schemaVersion":VERSION,"scope":SCOPE,"source":"native_account_rule_state","configuration":config,
            "configurationDigest":config_digest,"sources":proofs,"journal":journal,"journalDigest":journal_digest,
            "capturePolicy":"all_state_changes_settlements_source_decisions_and_first_post_fill",
            "coverage":decorate(&population,json!({"advanceCount":receipt.advance_count,"advanceDigest":receipt.advance_digest,"retainedAdvanceCount":advances}))});
        if !verified_checks.is_empty() {
            let has_daily = verified_blocks.contains_key("daily_trade_limit");
            let rules: Vec<_> = config["riskSpec"]["rules"]["preEntry"].as_array().expect("verified rule group")
                .iter().filter_map(|rule| {
                    let rule_digest = digest(rule);
                    verified_rules.contains(&rule_digest).then(|| json!({"scope":"preEntry","rule":rule,"ruleDigest":rule_digest}))
                }).collect();
            account["entryRiskVerification"] = json!({"schemaVersion":"entry-risk-verification.v1",
                "configurationDigest":config_digest,"checks":verified_checks,"rules":rules,
                "entryFills":if has_daily { &filled_entries[..last_risk_fill_prefix] } else { &[] }});
        }
        let mut economic = Sha256::new();
        for trade in trades {
            economic.update(
                take_fields(
                    &trade.row,
                    &[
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
                    ],
                )
                .to_string(),
            );
            economic.update(b"\n");
        }
        let account_digest = digest(&account);
        let mut replay = json!({"schemaVersion":"shared-replay-proof.v1","runId":input.spec.run_id,"workflowId":request["workflowId"],
            "startTime":utc_clock(input.spec.start),"endTime":utc_clock(input.spec.end),"timeframe":request["timeframe"],"observedBars":bars,"expectedBars":bars,
            "economicDigest":format!("{:x}",economic.finalize()),"accountLedgerDigest":account_digest});
        if let Some((entry, source)) = source_open.zip(terminal_source) {
            replay["terminalOpenPosition"] = json!({"sourceSignalKey":source.key,"symbol":input.spec.symbol(),
                "side":entry.side.position(),"quantity":entry.quantity,"entryPrice":entry.price,"entryTime":utc_clock(entry.filled_at)});
        }
        let counts = json!({"sourceOccurrences":sources.len()+non_entry,"riskEvents":checked+risk_blocked,"orderEvents":checked,"tradeEvents":trades.len(),
            "riskBlocked":risk_blocked,"nonEntrySignals":non_entry,"filledEntries":filled_entries.len(),"notAdmitted":blocked-paired_orders.len()-paired_rejections+undisposed_sources.len(),
            "notFilled":not_filled-geometry_rejected-portfolio_cancellations,"rejectedOrders":0});
        inconsistent_admissions.extend(std::iter::repeat_n("short_circuited_source_filled".to_owned(), paired_fills));
        missing_account_evidence.extend(std::iter::repeat_n("missing_native_source_disposition".to_owned(), undisposed_sources.len()));
        let account_passed = missing_account_evidence.is_empty() && inconsistent_admissions.is_empty();
        let account_status = if !inconsistent_admissions.is_empty() {"FAIL"} else if account_passed {"PASS"} else {"INSUFFICIENT"};
        let fills_conserved = terminal.is_empty() || source_open.is_some();
        let status = if !risk_supported || account_passed && !fills_conserved { "FAIL" } else { account_status };
        let checks = json!({"completeEventPopulation":true,"uniqueSourceOccurrences":true,"riskSourceCoverage":true,"riskDecisionsSupported":risk_supported,
            "orderSourceCoverage":true,"admissionClassified":true,"tradeSourceCoverage":true,"uniqueTradeEvents":true,"entryIdentityMatches":true,
            "tradeChronology":settled_at_entry.is_empty(),"tradeEconomics":true,"accountRuleEvidence":account_passed,"filledEntryConservation":fills_conserved});
        let summary = json!({"schemaVersion":VERSION,"status":account_status,"scope":SCOPE,"crossRunnerParity":false,
            "deferredRuleCount":0,"dischargedRuleCount":0,"retainedObservationCount":advances,"missing":missing_account_evidence,"reasons":inconsistent_admissions});
        let identity = input.spec.request_identity.clone().unwrap_or_else(|| json!({"tenantId":"","userId":"","workflowId":request["workflowId"],"workflowVersion":request["workflowVersion"],
            "workflowHash":null,"requestHash":digest(request),"candidateHash":null,"planHash":null,"engineDigest":null,"executionContractHash":null,
            "sourceFingerprint":null,"window":{"startTime":utc_clock(input.spec.start),"endTime":utc_clock(input.spec.end)}}));
        let source_digest = match &input.replay {
            ReportReplay::MarketMomentum { .. } => format!("{:x}", source_stream.finalize()),
            ReportReplay::SingleClock(report) => report.source_digest.clone(),
        };
        let mut attestation = json!({"schemaVersion":"shared-account-audit-receipt.v1","auditorVersion":"shared-account-native-audit.v1",
            "source":"native_shared_account_audit","status":"PASS","checks":{"configuration":true,"sourceCoverage":true,"journalChronology":true,
                "admissionDisposition":true,"fillSettlementIdentity":true,"accountStateTransitions":true},
            "requestIdentityDigest":digest(&identity),"executionDigest":digest(execution),"configurationDigest":config_digest,
            "riskSpecDigest":config["riskSpecDigest"],"accountLedgerDigest":account_digest,"replayProofDigest":digest(&replay),
            "sourceStreamDigest":source_digest,"countsDigest":digest(&counts),"causalChecksDigest":digest(&checks),
            "accountSummaryDigest":digest(&summary),"coverage":population});
        attestation["receiptDigest"] = json!(digest(&attestation));
        let mut reasons = if account_passed && !fills_conserved { vec!["filledEntryConservation".to_owned()] } else { inconsistent_admissions };
        if !risk_supported { reasons.insert(0, "riskDecisionsSupported".to_owned()); }
        let mut causal = json!({"schemaVersion":"simulation-causal-evidence.v3","status":status,"scope":"SHARED_HISTORICAL_REPLAY_STREAM",
            "source":"shared_historical_replay_core","crossRunnerParity":false,"checks":checks,"missing":missing_account_evidence,"reasons":reasons,"issueCounts":{},
            "sourceStreamDigest":source_digest,"sharedReplayProof":replay,"lastObservedBarClose":utc_clock(final_decision),
            "counts":counts,"accountRuleEvidence":summary});
        if status == "PASS" { causal["accountAuditReceipt"] = attestation; }
        Ok(Self {
            account,
            causal,
            checked,
            not_filled,
            geometry_rejected,
            portfolio_cancellations,
            risk_block_reasons,
            risk_input_errors,
            risk_supported,
            verified_blocks,
            preview_totals,
            orders,
        })
    }
}
