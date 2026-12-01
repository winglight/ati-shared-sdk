//! Replay isolated entries using shared bar, expiry, ATR and source evidence.

use std::collections::BTreeMap;

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

use super::{Program, report::Plan, session::CandidateCalendar};
use super::super::{Bar, account::utc_clock, historical::Frame,
    ml_projection::{bind_projected_signal, canonical_utf8, clock_label, executable_signal, hash},
    studio::{metrics::round, take_fields}};

pub(in crate::recorded) fn replay(
    program: &mut Program<'_>, workflow: &Value, plan: &Plan, source: (&[Bar], &[Frame]), start: i64,
    exit_override: Option<&Value>, workflow_hash: &str, source_identity: Option<&Value>,
) -> Result<(Value, Vec<Value>)> {
    let mut scan = program.ledger(workflow, start, plan.mode(), plan.execution, plan.risk_enabled(), exit_override)?;
    scan.bind_policy(plan)?;
    let (bars, _) = source;
    let (mut decisions, atr) = program.candidate_scan(bars, start, &mut scan)?;
    if plan.request["candidateLedgerCapture"]["clockProfile"] == "RTH_1M_TO_5M_V1" {
        let calendar = CandidateCalendar::from_request(&plan.request, program.source().0)?;
        decisions.bind_rth_clock(bars, &calendar)?;
    }
    let signals = decisions.observations().into_iter().map(|observation| observation.signal).collect::<Vec<_>>();
    let envelope = capture(program, workflow, plan, source, start, exit_override,
        (workflow_hash,source_identity), &signals, Some(&atr))?;
    Ok((envelope, signals))
}

#[allow(clippy::too_many_arguments)]
pub(in crate::recorded) fn capture(
    program: &Program<'_>, workflow: &Value, plan: &Plan, source: (&[Bar], &[Frame]), start: i64,
    exit_override: Option<&Value>, (workflow_hash, source_identity): (&str, Option<&Value>), signals: &[Value],
    observed_atr: Option<&[Option<f64>]>,
) -> Result<Value> {
    let (bars, frames) = source;
    let average_volumes: Vec<_> = frames.iter().map(Frame::average_volume).collect();
    let mut scan = program.ledger(workflow, start, plan.mode(), plan.execution, plan.risk_enabled(), exit_override)?;
    scan.bind_policy(plan)?;
    let computed_atr;
    let atr = match observed_atr {
        Some(values) => values,
        None => {
            scan.bind_model_projection();
            computed_atr = bars.iter().map(|&bar| scan.observe_candidate_atr(bar)).collect::<Vec<_>>();
            &computed_atr
        }
    };
    let mut batches = BTreeMap::<i64, Vec<Value>>::new();
    for signal in signals {
        batches.entry(clock_label(signal)?).or_default().push(signal.clone());
    }
    let alternate_clock = plan.request["candidateLedgerCapture"]["clockProfile"] == "RTH_1M_TO_5M_V1";
    let timeframe = program.source().1;
    let risks = risk_before_candidates(program, workflow, plan, (bars, &average_volumes), start, atr, batches, exit_override)?;
    let mut rows = Vec::with_capacity(risks.len());
    for (source_index, signal, risk_event) in risks {
        let source_bar = bars[source_index];
        let event_time = utc_clock(if alternate_clock { source_bar.end - 300 } else { source_bar.start });
        let candidate_timeframe = if alternate_clock { "5m" } else { timeframe };
        let side = if signal["action"] == "BUY" {"LONG"} else {"SHORT"};
        let ordinal = rows.len()+1;
        let identity = json!({"sourceRunId":plan.run_id,"ordinal":ordinal,"eventTime":event_time,
            "symbol":signal["symbol"],"timeframe":candidate_timeframe,"side":side});
        let candidate_id = format!("candidate_{}", &hash(&identity)?[..24]);
        let settlements = isolated_settlements(program, workflow, plan, (bars, &average_volumes), atr, source_index, &signal, exit_override)?;
        let first = settlements.first().ok_or_else(|| invalid("candidate_ledger_capture_requires_one_closed_counterfactual_trade"))?;
        let initial_risk = scan.candidate_initial_risk(&signal, first["entryPrice"].as_f64().unwrap_or_default())
            .ok_or_else(|| invalid("candidate_ledger_capture_initial_risk_unavailable"))?;
        let quantity: f64 = settlements.iter().map(|trade| trade["quantity"].as_f64().unwrap_or_default()).sum();
        let original = first["entryOrder"]["filledEntryQuantity"].as_f64().unwrap_or_default();
        if quantity <= 0.0 || (quantity-original).abs() > 1e-8 {
            return Err(invalid("candidate_ledger_capture_counterfactual_position_not_closed"));
        }
        let risk = initial_risk * quantity * first["pointValue"].as_f64().unwrap_or_default();
        if !risk.is_finite() || risk <= 0.0 { return Err(invalid("candidate_ledger_capture_initial_risk_invalid")); }
        let pnl: f64 = settlements.iter().map(|trade| trade["pnl"].as_f64().unwrap_or_default()).sum();
        let observed = settlements.last().expect("at least one settlement")["exitTime"].as_str()
            .and_then(|time| chrono::DateTime::parse_from_rfc3339(time).ok())
            .ok_or_else(|| invalid("candidate_ledger_capture_outcome_clock_invalid"))?.timestamp();
        if observed <= source_bar.end { return Err(invalid("candidate_ledger_capture_outcome_clock_invalid")); }
        let mut signal_context = signal.as_object().ok_or_else(|| invalid("candidate signal context missing"))?.clone();
        for key in ["preEntryRisk", "riskDecision", "riskAdjustments"] {
            signal_context.remove(key);
        }
        let mut row = json!({"candidateId":candidate_id,"sourceOrdinal":ordinal,"eventTime":event_time,
            "availableAt":utc_clock(source_bar.end),"symbol":signal["symbol"],"timeframe":candidate_timeframe,"side":side,
            "signalContext":signal_context,"riskStateBeforeCandidate":take_fields(&risk_event,
                &["decision","source","quantity","reasons","ruleResults","adjustments"]),
            "acceptedByRule":matches!(risk_event["decision"].as_str(),Some("allow" | "degrade")),
            "netRAfterEe":round(pnl/risk,10),"profitableAfterCosts":pnl>0.0,"outcomeAvailableAt":utc_clock(observed)});
        if alternate_clock {
            row["executionEventTime"] = json!(utc_clock(source_bar.start));
            row["executionAvailableAt"] = json!(utc_clock(source_bar.end));
            row["executionTimeframe"] = json!(timeframe);
        }
        rows.push(row);
    }
    if rows.is_empty() { return Err(invalid("candidate_ledger_capture_requires_entry_candidates")); }
    let mut envelope = json!({"schemaVersion":"candidate-ledger.v1","upstreamStrategySpecRef":{
        "strategyId":plan.request["workflowId"],"version":plan.request["workflowVersion"],"specHash":workflow_hash},
        "sourceRunId":plan.run_id,"sourceSignalCount":rows.len(),"droppedCandidateCount":0,"coverageComplete":true,"rows":rows});
    if alternate_clock {
        envelope["candidateClockProfile"] = plan.request["candidateLedgerCapture"]["clockProfile"].clone();
        envelope["executionTimeframe"] = json!(timeframe);
    }
    if let Some(identity) = source_identity {
        envelope["sourceIdentity"] = identity.clone();
    }
    envelope["sourceRunHash"] = json!(format!("{:x}", Sha256::digest(canonical_utf8(&envelope)?.as_bytes())));
    Ok(envelope)
}

#[allow(clippy::too_many_arguments)]
fn risk_before_candidates(
    program: &Program<'_>, workflow: &Value, plan: &Plan, source: (&[Bar], &[Option<f64>]), start: i64, atr: &[Option<f64>],
    mut batches: BTreeMap<i64, Vec<Value>>, exit_override: Option<&Value>,
) -> Result<Vec<(usize, Value, Value)>> {
    let (bars, average_volumes) = source;
    let mut ledger = program.ledger(workflow, start, plan.mode(), plan.execution, plan.risk_enabled(), exit_override)?;
    ledger.bind_policy(plan)?;
    ledger.bind_model_projection();
    let mut risks = Vec::new();
    for (index, &bar) in bars.iter().enumerate() {
        ledger.average_volume = average_volumes[index];
        let open = ledger.open_counterfactual_bar(bar, index.checked_sub(1).and_then(|prior| atr[prior]), atr[index])?;
        let mut eligible = Vec::new();
        for mut signal in batches.remove(&bar.start).unwrap_or_default() {
            bind_projected_signal(&mut signal, atr[index])?;
            let mut event = ledger.projected_risk(bar, &signal, &plan.request)?;
            if matches!(signal["action"].as_str(), Some("BUY" | "SELL")) {
                ledger.update_candidate_daily_risk(bar, &mut event)?;
                risks.push((index,signal.clone(),event.clone()));
            }
            eligible.extend(executable_signal(signal, &event, &plan.request));
        }
        ledger.close_projected_bar(bar, open, eligible, program.source().0, index+1==bars.len())?;
    }
    Ok(risks)
}

#[allow(clippy::too_many_arguments)]
fn isolated_settlements(
    program: &Program<'_>, workflow: &Value, plan: &Plan, source: (&[Bar], &[Option<f64>]), atr: &[Option<f64>], source_index: usize,
    signal: &Value, exit_override: Option<&Value>,
) -> Result<Vec<Value>> {
    let (bars, average_volumes) = source;
    let mut ledger = program.ledger(workflow, bars[source_index].start, plan.mode(), plan.execution, plan.risk_enabled(), exit_override)?;
    ledger.bind_policy(plan)?;
    ledger.isolate_candidate();
    let mut settlements = Vec::new();
    for (index, &bar) in bars.iter().enumerate().skip(source_index) {
        ledger.average_volume = average_volumes[index];
        let open = ledger.open_counterfactual_bar(bar, index.checked_sub(1).and_then(|prior| atr[prior]), atr[index])?;
        let batch = if index == source_index {vec![signal.clone()]} else {Vec::new()};
        let result = ledger.close_projected_bar(bar, open, batch, program.source().0, index+1==bars.len())?;
        settlements.extend(result.trades);
        if !settlements.is_empty() && ledger.position_snapshot().quantity == 0.0 { break; }
    }
    Ok(settlements)
}
