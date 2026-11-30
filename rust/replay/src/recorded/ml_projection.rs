//! Project frozen model decisions onto exact, independently acquired bar clocks.

use std::{collections::{BTreeMap, BTreeSet}, io::{Read, Write}};

use chrono::{DateTime, SecondsFormat, Utc};
use serde::{Deserialize, Deserializer, Serialize, de::Error};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

mod candidate;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ClockedBar {
    #[serde(deserialize_with = "parse_clock")]
    timestamp: DateTime<Utc>,
    #[serde(deserialize_with = "parse_clock")]
    close_time: DateTime<Utc>,
    close: f64,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Decision {
    source_ordinal: usize,
    #[serde(deserialize_with = "parse_clock")]
    decision_time: DateTime<Utc>,
    symbol: String,
    #[serde(rename = "split")]
    _split: String,
    action: Option<String>,
    score: Option<f64>,
    signal_receipt: Option<Value>,
    target_position: Option<i8>,
    confidence: Option<f64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Overlay {
    schema_version: String,
    model_strategy_id: String,
    stage_attempt_id: String,
    candidate_models_hash: Option<String>,
    policy_candidates_hash: Option<String>,
    action_spec_hash: Option<String>,
    decision_policy_hash: String,
    dataset_hash: String,
    coverage_complete: bool,
    decisions: Vec<Decision>,
    output_contract: Option<Value>,
    confidence_policy: Option<Value>,
    timeframe: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Packet {
    symbol: String,
    bars: Vec<ClockedBar>,
    overlay: Overlay,
}

#[derive(Clone, Copy)]
enum Flavor { Score, Standard, Target }

fn parse_clock<'de, D: Deserializer<'de>>(input: D) -> std::result::Result<DateTime<Utc>, D::Error> {
    let value = String::deserialize(input)?;
    DateTime::parse_from_rfc3339(&value).map(|clock| clock.with_timezone(&Utc)).map_err(D::Error::custom)
}

fn probability(value: Option<f64>) -> Result<f64> {
    value.filter(|number| (0.0..=1.0).contains(number)).ok_or_else(|| invalid("ml_probability_invalid"))
}

fn utc(time: DateTime<Utc>) -> String {
    let precision = if time.timestamp_subsec_nanos() == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros };
    time.to_rfc3339_opts(precision, false)
}

struct CanonicalJson;

impl serde_json::ser::Formatter for CanonicalJson {
    fn write_f64<W: ?Sized + Write>(&mut self, writer: &mut W, value: f64) -> std::io::Result<()> {
        let text = format!("{value:?}");
        if let Some((mantissa, exponent)) = text.split_once('e') {
            let exponent: i32 = exponent.parse().expect("formatted numeric exponent");
            write!(writer, "{mantissa}e{exponent:+03}")
        } else {
            writer.write_all(text.as_bytes())
        }
    }
}

fn canonical_json(value: &Value) -> Result<String> {
    let mut buffer = Vec::new();
    value.serialize(&mut serde_json::Serializer::with_formatter(&mut buffer, CanonicalJson))?;
    let text = std::str::from_utf8(&buffer)?;
    Ok(super::single_clock::lifecycle::ascii_json(text).into_owned())
}

fn hash(value: &Value) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(canonical_json(value)?.as_bytes())))
}

pub(in crate::recorded) fn occurrence_key(signal: &Value) -> Result<String> {
    let json = canonical_json(signal)?;
    let mut digest = Sha256::new();
    digest.update(json.as_bytes());
    digest.update(b":0");
    Ok(format!("{:x}", digest.finalize()))
}

fn confidence_filter(receipt: &Value, policy: &Value) -> Result<Value> {
    let mut action = "HOLD";
    let mut passed = false;
    let status = receipt["status"].as_str().ok_or_else(|| invalid("ml_signal_status_invalid"))?;
    let threshold = probability(policy["confidenceThreshold"].as_f64())?;
    if policy["thresholdPath"] != "signal.confidence" || policy["owner"] != "SHARED_SDK"
        || policy["schemaVersion"] != "ati.ml_confidence_policy.v1"
    {
        return Err(invalid("ml_confidence_policy_invalid"));
    }
    let reason = if status == "OK" {
        let proposed = receipt["signal"]["action"].as_str().filter(|action| matches!(*action, "BUY" | "SELL" | "HOLD"))
            .ok_or_else(|| invalid("ml_signal_action_invalid"))?;
        if proposed == "HOLD" { "MODEL_HOLD" } else {
            passed = probability(receipt["signal"]["confidence"].as_f64())? >= threshold;
            if passed { action = proposed; "CONFIDENCE_PASSED" } else { "LOW_CONFIDENCE" }
        }
    } else {
        if !matches!(status, "ABSTAIN" | "NOT_READY" | "ERROR") || !receipt["signal"].is_null() {
            return Err(invalid("ml_signal_status_payload_mismatch"));
        }
        status
    };
    Ok(json!({"sourceInferenceId":receipt["inferenceId"],"policyRef":hash(policy)?,
        "thresholdPath":policy["thresholdPath"],"threshold":policy["confidenceThreshold"],"confidencePassed":passed,
        "reasonCode":reason,"effectiveAction":action}))
}

impl Overlay {
    fn flavor(&self) -> Result<Flavor> {
        let valid_digest = |value: &str| value.len() == 64;
        if !self.coverage_complete || self.decisions.is_empty() || self.model_strategy_id.is_empty()
            || self.stage_attempt_id.is_empty() || !valid_digest(&self.decision_policy_hash)
            || !valid_digest(&self.dataset_hash)
        {
            return Err(invalid("ml_overlay_identity_invalid"));
        }
        match self.schema_version.as_str() {
            "ml-signal-score-overlay.v1" if self.candidate_models_hash.as_deref().is_some_and(valid_digest) => Ok(Flavor::Score),
            "ml-signal-score-overlay.v2" if self.candidate_models_hash.as_deref().is_some_and(valid_digest)
                && self.output_contract.as_ref().is_some_and(|contract| contract["decisionContract"] == "SIGNAL_SCORE")
                && self.confidence_policy.is_some() && self.timeframe.as_ref().is_some_and(|value| !value.is_empty()) => Ok(Flavor::Standard),
            "ml-target-position-overlay.v1" if self.policy_candidates_hash.as_deref().is_some_and(valid_digest)
                && self.action_spec_hash.as_deref().is_some_and(valid_digest) => Ok(Flavor::Target),
            _ => Err(invalid("ml_overlay_identity_invalid")),
        }
    }
}

fn project(packet: Packet) -> Result<Value> {
    let overlay = packet.overlay;
    let flavor = overlay.flavor()?;
    let family = if matches!(flavor, Flavor::Target) { "ml_target_position_overlay" } else { "ml_signal_score_overlay" };
    let symbol = packet.symbol.trim().to_ascii_uppercase();
    let mut clocks = BTreeMap::new();
    for bar in packet.bars {
        if clocks.insert(bar.close_time, bar).is_some() {
            return Err(invalid(format!("{family}_duplicate_bar_close")));
        }
    }

    let mut signals = Vec::new();
    let mut ordinal = BTreeSet::new();
    let mut last_time = None;
    let mut counts = [0usize; 3];
    let mut previous_target = 0;
    for decision in &overlay.decisions {
        if decision.source_ordinal == 0 || !ordinal.insert(decision.source_ordinal)
            || last_time.is_some_and(|previous| decision.decision_time <= previous)
        {
            return Err(invalid(format!("{family}_decision_identity_invalid")));
        }
        last_time = Some(decision.decision_time);
        let bar = clocks.get(&decision.decision_time)
            .ok_or_else(|| invalid(format!("{family}_bar_not_found:{}", decision.source_ordinal)))?;
        if decision.symbol.trim().to_ascii_uppercase() != symbol {
            return Err(invalid(format!("{family}_symbol_mismatch:{}", decision.source_ordinal)));
        }
        let mut model = json!({"sourceOrdinal":decision.source_ordinal,
            "modelStrategyId":overlay.model_strategy_id,"stageAttemptId":overlay.stage_attempt_id});
        let (action, reason, target) = match flavor {
            Flavor::Target => {
                let target = decision.target_position.filter(|target| (-1..=1).contains(target))
                    .ok_or_else(|| invalid("ml_target_position_invalid"))?;
                let confidence = probability(decision.confidence)?;
                counts[(target + 1) as usize] += 1;
                if target == previous_target { continue; }
                let action = match (target, previous_target) {
                    (1, _) => "BUY", (-1, _) => "SELL", (0, 1) => "EXIT_LONG", _ => "EXIT_SHORT",
                };
                let transition = (target, previous_target);
                previous_target = target;
                model["targetPosition"] = json!(target);
                model["confidence"] = json!(confidence);
                (action, "verified_ml_target_position_transition", Some(transition))
            }
            Flavor::Score | Flavor::Standard => {
                let action = decision.action.as_deref().ok_or_else(|| invalid("ml_signal_score_action_invalid"))?;
                match action {
                    "BUY" => counts[0] += 1,
                    "SELL" => counts[1] += 1,
                    "NO_SCORE" => counts[2] += 1,
                    _ => return Err(invalid("ml_signal_score_action_invalid")),
                }
                model["action"] = json!(action);
                model["score"] = json!(decision.score);
                if matches!(flavor, Flavor::Standard) {
                    let receipt = decision.signal_receipt.as_ref().filter(|_| decision.score.is_none())
                        .ok_or_else(|| invalid("ml_standard_overlay_receipt_required_score_forbidden"))?;
                    let contract = overlay.output_contract.as_ref().expect("checked model contract");
                    let clock = |key: &str| receipt[key].as_str().and_then(|value| DateTime::parse_from_rfc3339(value).ok());
                    if receipt["schemaVersion"] != "ati.ml_signal.v1" || receipt["bundleRef"] != json!(overlay.candidate_models_hash)
                        || receipt["symbol"] != decision.symbol || receipt["timeframe"] != json!(overlay.timeframe)
                        || receipt["contractRef"] != hash(contract)? || !receipt["candidate"].is_null()
                        || clock("decisionTime") != Some(decision.decision_time.fixed_offset())
                        || clock("informationCutoff").zip(clock("availableAt")).zip(clock("validUntil"))
                            .is_none_or(|((cutoff, available), expires)| cutoff > decision.decision_time
                                || available < decision.decision_time || expires <= available)
                    {
                        return Err(invalid("ml_overlay_signal_identity_invalid"));
                    }
                    let filtered = confidence_filter(receipt, overlay.confidence_policy.as_ref().expect("checked confidence policy"))?;
                    let expected = if action == "NO_SCORE" { "HOLD" } else { action };
                    if filtered["effectiveAction"] != expected { return Err(invalid("ml_overlay_effective_action_mismatch")); }
                    model["signalReceipt"] = receipt.clone();
                    model["confidenceFilter"] = filtered;
                } else if decision.signal_receipt.is_some() || probability(decision.score).is_err() {
                    return Err(invalid("ml_legacy_overlay_score_required"));
                }
                if action == "NO_SCORE" { continue; }
                (action, "verified_ml_signal_score", None)
            }
        };
        let mut signal = json!({"action":action,"side":action,"symbol":symbol,"timestamp":utc(bar.timestamp),
            "entryPrice":bar.close,"price":bar.close,"reason":reason,"modelDecision":model});
        if let Some((target, previous)) = target {
            signal["targetPosition"] = json!(target);
            signal["previousTargetPosition"] = json!(previous);
            signal["targetPositionTransition"] = json!(true);
        }
        signals.push(signal);
    }
    let total = counts.iter().sum::<usize>();
    let mut metrics = json!({"schemaVersion":overlay.schema_version,"modelStrategyId":overlay.model_strategy_id,
        "stageAttemptId":overlay.stage_attempt_id,"decisionPolicyHash":overlay.decision_policy_hash,"datasetHash":overlay.dataset_hash,
        "expectedHoldoutDecisions":overlay.decisions.len(),"matchedHoldoutDecisions":total,"coverageComplete":total == overlay.decisions.len()});
    match flavor {
        Flavor::Target => {
            metrics["policyCandidatesHash"] = json!(overlay.policy_candidates_hash);
            metrics["actionSpecHash"] = json!(overlay.action_spec_hash);
            metrics["shortDecisions"] = json!(counts[0]);
            metrics["flatDecisions"] = json!(counts[1]);
            metrics["longDecisions"] = json!(counts[2]);
            metrics["positionTransitions"] = json!(signals.len());
            metrics["orderAuthority"] = json!("EXTERNAL_ONLY");
        }
        _ => {
            metrics["candidateModelsHash"] = json!(overlay.candidate_models_hash);
            metrics["buyDecisions"] = json!(counts[0]);
            metrics["sellDecisions"] = json!(counts[1]);
            metrics["noScoreDecisions"] = json!(counts[2]);
        }
    }
    Ok(json!({"signals":signals,"metrics":metrics}))
}

pub(crate) fn run(source: impl Read, output: impl Write) -> Result<()> {
    let packet: Value = serde_json::from_reader(source)?;
    let projected = if packet["overlay"]["schemaVersion"].as_str()
        .is_some_and(|schema| schema.starts_with("ml-candidate-decision-overlay."))
    {
        serde_json::from_value::<candidate::Packet>(packet)?.project()?
    } else {
        project(serde_json::from_value(packet)?)?
    };
    serde_json::to_writer(output, &projected)?;
    Ok(())
}

pub(super) fn project_market_bars(overlay: Value, symbol: &str, bars: &[super::Bar]) -> Result<Value> {
    let bars = bars.iter().map(|bar| {
        let timestamp = DateTime::from_timestamp(bar.start, 0).ok_or_else(|| invalid("ml_signal_source_timestamp_invalid"))?;
        let close_time = DateTime::from_timestamp(bar.end, 0).ok_or_else(|| invalid("ml_signal_source_close_time_invalid"))?;
        Ok(ClockedBar {timestamp, close_time, close:bar.close})
    }).collect::<Result<Vec<_>>>()?;
    project(Packet { symbol: symbol.to_owned(), bars, overlay: serde_json::from_value(overlay)? })
}
