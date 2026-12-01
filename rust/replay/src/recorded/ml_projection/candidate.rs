//! Match frozen Candidate Filter decisions to the source workflow's observations.

use std::collections::{BTreeMap, BTreeSet};

use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid};

use super::{canonical_json, confidence_filter, hash, identified_occurrence, parse_clock, probability};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Packet {
    overlay: Overlay,
    input_signals: Vec<Observation>,
    primary_symbol: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Observation {
    pub(in crate::recorded) signal: Value,
    event_time: Option<String>,
    decision_time: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Overlay {
    schema_version: String,
    source_run_id: String,
    source_run_hash: String,
    model_strategy_id: String,
    stage_attempt_id: String,
    candidate_models_hash: String,
    decision_policy_hash: String,
    dataset_hash: String,
    coverage_complete: bool,
    unregistered_candidate_action: String,
    decisions: Vec<Decision>,
    output_contract: Option<Value>,
    confidence_policy: Option<Value>,
    timeframe: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Decision {
    source_ordinal: usize,
    candidate_id: String,
    #[serde(deserialize_with = "parse_clock")]
    event_time: DateTime<Utc>,
    #[serde(deserialize_with = "parse_clock")]
    decision_time: DateTime<Utc>,
    symbol: String,
    side: String,
    #[serde(rename = "split")]
    _split: String,
    score: Option<f64>,
    signal_receipt: Option<Value>,
    action: String,
}

type ClockIdentity = (DateTime<Utc>, DateTime<Utc>, String, String);

fn clock(value: Option<&str>) -> Result<DateTime<Utc>> {
    value.and_then(|value| DateTime::parse_from_rfc3339(value).ok())
        .map(|value| value.with_timezone(&Utc))
        .ok_or_else(|| invalid("ml_decision_overlay_signal_clock_unavailable"))
}

fn veto(signal: &mut Value, action: &str, reason: &str) {
    signal["_mlCandidateInputAction"] = json!(action);
    signal["action"] = json!("HOLD");
    signal["side"] = json!("HOLD");
    signal["reason"] = json!(reason);
}

#[derive(Default)]
pub(in crate::recorded) struct ReplayInput {
    observations: Vec<Observation>,
    occurrences: BTreeMap<String, usize>,
}

impl ReplayInput {
    pub(in crate::recorded) fn observations(self) -> Vec<Observation> {
        self.observations
    }

    pub(in crate::recorded) fn observe(
        &mut self, mut signal: Value, bar: super::super::Bar, atr: Option<f64>,
    ) -> Result<()> {
        use super::super::account::utc_clock;

        signal["experimentId"] = json!("baseline");
        signal["timestamp"] = json!(utc_clock(bar.start));
        let canonical = canonical_json(&signal)?;
        let occurrence = self.occurrences.entry(canonical.clone()).or_insert(0);
        signal["sourceSignalKey"] = json!(identified_occurrence(&canonical, *occurrence));
        *occurrence += 1;
        if signal["atr"].is_null() && let Some(atr) = atr {
            signal["atr"] = json!(atr);
        }
        let is_entry = matches!(signal["action"].as_str(), Some("BUY" | "SELL" | "LONG" | "SHORT"));
        self.observations.push(Observation { signal,
            event_time:is_entry.then(||utc_clock(bar.start)),decision_time:is_entry.then(||utc_clock(bar.end)) });
        Ok(())
    }

    pub(in crate::recorded) fn project(self, overlay: Value, symbol: &str) -> Result<Value> {
        Packet {overlay:serde_json::from_value(overlay)?,input_signals:self.observations,primary_symbol:symbol.to_owned()}.project()
    }

    pub(in crate::recorded) fn bind_rth_clock(
        &mut self, bars: &[super::super::Bar], calendar: &super::super::single_clock::session::CandidateCalendar,
    ) -> Result<()> {
        use super::super::account::utc_clock;

        for observation in &mut self.observations {
            if observation.event_time.is_none() { continue; }
            let label = super::clock_label(&observation.signal)?;
            let slot = bars.binary_search_by_key(&label, |bar| bar.start)
                .map_err(|_| invalid("candidate_clock_native_atr20_bar_missing"))?;
            let bar = bars[slot];
            observation.signal["atr"] = json!(calendar.validate(bar, &observation.signal["metadata"])?);
            observation.event_time = Some(utc_clock(bar.end - 300));
            observation.decision_time = Some(utc_clock(bar.end));
        }
        Ok(())
    }
}

impl Packet {
    pub(in crate::recorded) fn project(self) -> Result<Value> {
        let Overlay {
            schema_version, source_run_id, source_run_hash, model_strategy_id, stage_attempt_id,
            candidate_models_hash, decision_policy_hash, dataset_hash, coverage_complete,
            unregistered_candidate_action, decisions, output_contract, confidence_policy, timeframe,
        } = self.overlay;
        let standard = match schema_version.as_str() {
            "ml-candidate-decision-overlay.v1" => false,
            "ml-candidate-decision-overlay.v2" => true,
            _ => return Err(invalid("ml_candidate_overlay_version_invalid")),
        };
        if !coverage_complete || unregistered_candidate_action != "VETO" || decisions.is_empty()
            || [&source_run_id, &model_strategy_id, &stage_attempt_id].iter().any(|value| value.is_empty())
            || [&source_run_hash, &candidate_models_hash, &decision_policy_hash, &dataset_hash]
                .iter().any(|value| value.len() != 64)
        {
            return Err(invalid("ml_candidate_overlay_identity_invalid"));
        }
        let contract_ref = if standard {
            let contract = output_contract.as_ref().filter(|contract| contract["decisionContract"] == "CANDIDATE_FILTER")
                .ok_or_else(|| invalid("ml_overlay_output_contract_role_mismatch"))?;
            Some(hash(contract)?)
        } else { None };
        let mut by_ordinal = BTreeMap::new();
        let mut by_clock = BTreeMap::<ClockIdentity, _>::new();
        for decision in &decisions {
            if decision.source_ordinal == 0 || decision.decision_time <= decision.event_time || decision.candidate_id.is_empty()
                || !matches!(decision.side.as_str(), "LONG" | "SHORT") || !matches!(decision.action.as_str(), "ACCEPT" | "VETO")
                || by_ordinal.insert(decision.source_ordinal, decision).is_some()
            {
                return Err(invalid("ml_candidate_overlay_decision_invalid"));
            }
            let key = (decision.event_time, decision.decision_time, decision.symbol.to_ascii_uppercase(), decision.side.clone());
            if standard && by_clock.insert(key, decision).is_some() {
                return Err(invalid("ml_candidate_clock_identity_ambiguous"));
            }
        }
        let (mut ordinal, mut accepted, mut vetoed, mut unregistered) = (0, 0, 0, 0);
        let mut matched = BTreeSet::new();
        let mut resolved = Vec::with_capacity(self.input_signals.len());
        for Observation { mut signal, event_time, decision_time } in self.input_signals {
            let action = signal["action"].as_str().filter(|action| !action.is_empty())
                .or_else(|| signal["side"].as_str()).unwrap_or("").trim().to_ascii_uppercase();
            let side = match action.as_str() {
                "BUY" | "LONG" => "LONG",
                "SELL" | "SHORT" => "SHORT",
                _ => { resolved.push(signal); continue; }
            };
            ordinal += 1;
            let source = (clock(event_time.as_deref())?, clock(decision_time.as_deref())?,
                signal["symbol"].as_str().filter(|symbol| !symbol.is_empty())
                    .unwrap_or(&self.primary_symbol).trim().to_ascii_uppercase(), side.to_owned());
            let known = if standard { by_clock.get(&source) } else { by_ordinal.get(&ordinal) };
            let Some(decision) = known else {
                veto(&mut signal, &action, "ML Candidate Filter vetoed an unregistered candidate");
                signal["modelDecision"] = json!({"action":"VETO","reason":"UNREGISTERED_CANDIDATE_FAIL_CLOSED"});
                unregistered += 1;
                resolved.push(signal);
                continue;
            };
            if source.0 != decision.event_time || source.1 != decision.decision_time
                || source.2 != decision.symbol.trim().to_ascii_uppercase() || source.3 != decision.side
            {
                return Err(invalid(format!("ml_decision_overlay_identity_mismatch:{ordinal}")));
            }
            matched.insert(decision.source_ordinal);
            let mut model = json!({"candidateId":decision.candidate_id,"sourceOrdinal":decision.source_ordinal,
                "action":decision.action,"score":decision.score,"modelStrategyId":model_strategy_id,"stageAttemptId":stage_attempt_id});
            if let Some(contract) = &contract_ref {
                let receipt = decision.signal_receipt.as_ref().filter(|_| decision.score.is_none())
                    .ok_or_else(|| invalid("ml_standard_overlay_receipt_required_score_forbidden"))?;
                let confidence = confidence_policy.as_ref().ok_or_else(|| invalid("ml_overlay_output_contract_required"))?;
                let binding = &receipt["candidate"];
                let candidate_action = if side == "LONG" { "BUY" } else { "SELL" };
                if receipt["schemaVersion"] != "ati.ml_signal.v1" || receipt["symbol"] != decision.symbol
                    || receipt["contractRef"] != *contract || receipt["bundleRef"] != candidate_models_hash
                    || receipt["timeframe"] != json!(timeframe) || timeframe.is_none()
                    || clock(receipt["decisionTime"].as_str())? != decision.decision_time
                    || clock(binding["candidateTime"].as_str())? != decision.decision_time
                    || clock(receipt["informationCutoff"].as_str())? > decision.decision_time
                    || clock(receipt["availableAt"].as_str())? < decision.decision_time
                    || clock(receipt["validUntil"].as_str())? <= clock(receipt["availableAt"].as_str())?
                    || binding["candidateId"] != decision.candidate_id || binding["candidateAction"] != candidate_action
                {
                    return Err(invalid("ml_overlay_candidate_binding_mismatch"));
                }
                let filtered = confidence_filter(receipt, confidence)?;
                let effective = filtered["effectiveAction"].as_str().expect("confidence filter action");
                if (effective != "HOLD" && effective != candidate_action)
                    || (effective != "HOLD") != (decision.action == "ACCEPT")
                {
                    return Err(invalid("ml_overlay_effective_action_mismatch"));
                }
                model["signalReceipt"] = receipt.clone();
                model["confidenceFilter"] = filtered;
            } else if decision.signal_receipt.is_some() || probability(decision.score).is_err() {
                return Err(invalid("ml_legacy_overlay_score_required"));
            }
            signal["modelDecision"] = model;
            if decision.action == "ACCEPT" {
                accepted += 1;
            } else {
                veto(&mut signal, &action, "ML Candidate Filter vetoed the registered candidate");
                vetoed += 1;
            }
            resolved.push(signal);
        }
        if matched.len() != by_ordinal.len() {
            let missing = by_ordinal.keys().filter(|ordinal| !matched.contains(*ordinal))
                .take(20).map(usize::to_string).collect::<Vec<_>>().join(",");
            return Err(invalid(format!("ml_decision_overlay_coverage_mismatch:{missing}")));
        }
        Ok(json!({"signals":resolved,"metrics":{
            "schemaVersion":schema_version,"sourceRunId":source_run_id,"modelStrategyId":model_strategy_id,
            "stageAttemptId":stage_attempt_id,"candidateModelsHash":candidate_models_hash,"decisionPolicyHash":decision_policy_hash,
            "datasetHash":dataset_hash,"sourceRunHash":source_run_hash,"expectedHoldoutDecisions":by_ordinal.len(),
            "matchedHoldoutDecisions":matched.len(),"acceptedHoldoutCandidates":accepted,"vetoedHoldoutCandidates":vetoed,
            "unregisteredCandidatesVetoed":unregistered,"coverageComplete":true,"unregisteredCandidateAction":"VETO",
        }}))
    }
}
