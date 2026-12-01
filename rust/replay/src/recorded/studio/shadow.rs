//! Canonical runtime parity artifacts from evidence owned by the Studio runner.

#[cfg(feature = "studio-script")]
use chrono::{DateTime, SecondsFormat};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};
use super::{ReportInput, Trade};

const LAYERS: [&str; 7] = ["features", "signals", "riskDecisions", "orders", "fills", "positions", "pnl"];
const SIGNAL_NOTE: &str = "Complete emitted workflow signal trace retained by the runner.";

pub(in crate::recorded) struct BacktestSignalEvidence {
    #[cfg(feature = "studio-script")]
    rows: Sha256,
    #[cfg(feature = "studio-script")]
    count: usize,
    missing_risk: bool,
}

impl BacktestSignalEvidence {
    #[cfg(feature = "studio-script")]
    pub(in crate::recorded) fn new() -> Self {
        Self { rows: Sha256::new_with_prefix(b"["), count: 0, missing_risk: false }
    }

    #[cfg(feature = "studio-script")]
    pub(in crate::recorded) fn record(&mut self, signals: &[Value]) -> Result<()> {
        for signal in signals {
            if signal["preEntryRisk"].is_object() {
                return Err(invalid("native Studio shadow requires supported workflow risk evidence"));
            }
            self.missing_risk |= matches!(signal["action"].as_str(),
                Some("BUY" | "SELL" | "LONG" | "SHORT" | "OPEN" | "ENTRY" | "REVERSE"));
            let canonical = canonical_signal(signal)?;
            if self.count != 0 { self.rows.update(b","); }
            self.rows.update(serde_json::to_vec(&canonical)?);
            self.count += 1;
        }
        Ok(())
    }

    fn layer(&self) -> Result<Value> {
        #[cfg(feature = "studio-script")]
        {
            let mut rows = self.rows.clone();
            rows.update(b"]");
            Ok(json!({"layer":"signals","evidenceLevel":"native_trace","note":SIGNAL_NOTE,
                "itemCount":self.count,"contentHash":format!("{:x}",rows.finalize())}))
        }
        #[cfg(not(feature = "studio-script"))]
        layer("signals", "native_trace", SIGNAL_NOTE, Some(&json!([])))
    }
}

fn hash(value: &Value) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(value)?)))
}

fn project(value: &Value, fields: &[&str]) -> Map<String, Value> {
    fields.iter().filter_map(|field| value.get(*field).map(|item| ((*field).to_owned(), item.clone()))).collect()
}

fn checked_hash(value: &Value, digest: &str, clock: &str) -> Result<bool> {
    let mut payload = value.as_object().ok_or_else(|| invalid("invalid Studio runtime shadow identity"))?.clone();
    let supplied = payload.remove(digest);
    payload.remove(clock);
    Ok(supplied.is_some_and(|supplied| supplied.as_str().is_some_and(|value| value.len() == 64))
        && value[digest] == hash(&Value::Object(payload))?)
}

fn sorted_projection(value: &Value, identity: &str, fields: &[&str]) -> Result<Vec<Value>> {
    let mut projected = value.as_array().ok_or_else(|| invalid("invalid Studio runtime shadow bindings"))?
        .iter().map(|row| Value::Object(project(row, fields))).collect::<Vec<_>>();
    projected.sort_by(|left, right| left[identity].as_str().cmp(&right[identity].as_str()));
    Ok(projected)
}

pub(in crate::recorded) fn validate_supported(request: &Value, workflow: &Value, simulation: bool) -> Result<()> {
    let input = &request["unifiedRuntimeShadow"];
    if input.is_null() { return Ok(()); }
    if input["schemaVersion"] != "unified-runtime-shadow-input.v1"
        || input.as_object().is_none_or(|fields| fields.iter().any(|(name, value)| {
            !matches!(name.as_str(), "schemaVersion" | "runManifest" | "effectiveRuntimePlan" | "profileSnapshots")
                && !value.is_null() && value.as_array().is_none_or(|items| !items.is_empty())
        }))
        || workflow["nodes"].as_array().is_none_or(|nodes| !nodes.iter().any(|node| {
            node["enabled"] == true && (node["type"] == "decision.agent_signal"
                || !simulation && cfg!(feature = "studio-script") && node["type"] == "decision.coded_signal")
        }) || nodes.iter().any(|node| {
            node["enabled"] != false && node["type"].as_str().is_some_and(|kind| kind.starts_with("feature."))
        }))
    {
        return Err(invalid("RUST_STUDIO_RUNTIME_SHADOW_EVIDENCE_UNSUPPORTED"));
    }
    Ok(())
}

fn canonical_evidence(value: &Value) -> Value {
    match value {
        Value::Object(fields) => Value::Object(fields.iter().map(|(key, field)| (key.clone(), canonical_evidence(field))).collect()),
        Value::Array(items) => Value::Array(items.iter().map(canonical_evidence).collect()),
        Value::Number(number) if number.is_f64() => {
            let value = number.as_f64().expect("finite JSON number");
            Value::String(if value == 0.0 { "0".into() } else { value.to_string() })
        }
        _ => value.clone(),
    }
}

#[cfg(feature = "studio-script")]
fn canonical_signal(signal: &Value) -> Result<Value> {
    let fields = signal.as_object().ok_or_else(|| invalid("invalid Studio runtime parity signal"))?;
    let mut result = Map::new();
    for (name, value) in fields {
        if name.starts_with('_') || matches!(name.as_str(), "experimentId" | "replaySource") { continue; }
        let value = match name.as_str() {
            "timestamp" | "eventTime" | "availableAt" | "observedAt" if !value.is_null() => {
                let clock = value.as_str().ok_or_else(|| invalid("Studio runtime parity requires an aware signal clock"))?;
                let clock = DateTime::parse_from_rfc3339(clock)?.to_utc();
                let precision = if clock.timestamp_subsec_micros() == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros };
                json!(clock.to_rfc3339_opts(precision, true))
            }
            "quantity" | "targetQuantity" | "riskAdjustedQuantity" | "price" | "entryPrice" | "stopPrice"
                | "confidence" | "score" if !value.is_null() => {
                let numeric = super::super::single_clock::lifecycle::numeric(value)
                    .ok_or_else(|| invalid("invalid Studio runtime parity signal decimal"))?;
                canonical_evidence(&json!(numeric))
            }
            _ => canonical_evidence(value),
        };
        result.insert(name.clone(), value);
    }
    Ok(Value::Object(result))
}

fn layer(name: &str, level: &str, note: &str, payload: Option<&Value>) -> Result<Value> {
    let mut result = json!({"layer":name,"evidenceLevel":level,"note":note});
    if let Some(payload) = payload {
        result["itemCount"] = json!(match payload {
            Value::Array(items) => items.len(),
            Value::Object(fields) => fields.len(),
            _ => 1,
        });
        result["contentHash"] = json!(hash(&canonical_evidence(payload))?);
    }
    Ok(result)
}

fn input_hash(manifest: &Value, plan: &Value) -> Result<String> {
    let mut input = project(manifest, &["workflowId","workflowVersion","strategySpecHash","randomSeed",
        "workflowEngineVersion","nodeRegistryVersion","datasetSnapshotIds","portfolioModelVersion",
        "riskModelVersion","instrumentMetadataVersions","sharedSdkProtocolFingerprint"]);
    input.get_mut("datasetSnapshotIds").and_then(Value::as_array_mut)
        .ok_or_else(|| invalid("missing Studio runtime shadow dataset identities"))?
        .sort_by(|left, right| left.as_str().cmp(&right.as_str()));
    for (name, key, fields) in [
        ("instrumentBindings", "instrumentId", &["instrumentId","instrumentRefHash","metadataVersion"][..]),
        ("policyRefs", "policyType", &["policyType","version","contentHash"][..]),
        ("profileRefs", "kind", &["kind","version","contentHash"][..]),
    ] {
        input.insert(name.into(), json!(sorted_projection(&plan[name], key, fields)?));
    }
    hash(&Value::Object(input))
}

fn runner_profile(execution: &Value, kind: &str, simulation: bool) -> Value {
    let mut result = match (kind, simulation) {
        ("fee", _) => json!({"commissionModel":execution["commissionModel"]}),
        ("cost", true) => json!({"slippageTicks":execution["slippageTicks"]}),
        ("cost", false) => json!({"slippageModel":nested_profile(execution["slippageModel"].clone())}),
        ("fill", true) => json!({"fillModel":execution["fillModel"]}),
        ("fill", false) => json!({"fillModel":nested_profile(execution["fillModel"].clone())}),
        ("execution", true) => json!({"initialCash":execution["initialCash"],"defaultQuantity":execution["defaultQuantity"]}),
        ("execution", false) => json!({"initialCash":execution["initialCash"],"defaultQuantity":execution["defaultQuantity"],
            "currency":execution["currency"],"allowPyramiding":execution["allowPyramiding"],"flattenAtEnd":execution["flattenAtEnd"]}),
        _ => unreachable!("fixed Studio shadow profile kinds"),
    };
    if (kind, simulation) == ("fee", false) && !execution["commissionPerContract"].is_null() {
        result["commissionPerContract"] = execution["commissionPerContract"].clone();
    }
    canonical_evidence(&result)
}

fn nested_profile(value: Value) -> Value {
    match value {
        Value::Object(fields) => Value::Object(fields.into_iter().filter(|(_, value)| !value.is_null())
            .map(|(key, value)| (key, nested_profile(value))).collect()),
        Value::Array(items) => Value::Array(items.into_iter().map(nested_profile).collect()),
        value => value,
    }
}

fn capture(request: &Value, run_id: &str, captured_at: &Value, simulation: bool, layers: Vec<Value>) -> Result<Value> {
    let input = &request["unifiedRuntimeShadow"];
    let manifest = &input["runManifest"];
    let plan = &input["effectiveRuntimePlan"];
    let environment = if simulation { "simulation" } else { "backtest" };
    let profiles = plan["profileRefs"].as_array().ok_or_else(|| invalid("missing Studio runtime shadow profiles"))?;
    let execution = &request["execution"];
    let snapshots = input["profileSnapshots"].as_array().filter(|items| !items.is_empty());
    for (kind, key) in [("fee","feeProfileId"),("cost","costProfileId"),("fill","fillProfileId"),("execution","executionProfileId")] {
        let identity = &execution[key];
        if identity.as_str().is_none_or(str::is_empty) {
            return Ok(failed("UnifiedRuntimeContractError", &format!("runner execution config is missing explicit {kind}ProfileId")));
        }
        let Some(profile) = profiles.iter().find(|row| row["kind"] == kind && row["profileId"] == *identity) else {
            return Ok(failed("UnifiedRuntimeContractError", &format!("runner {kind}ProfileId does not match EffectiveRuntimePlan")));
        };
        if let Some(snapshots) = snapshots {
            let invalid_contract = || failed("ValidationError", "Unified runtime shadow input failed strict contract validation.");
            let Some(snapshot) = snapshots.iter().find(|row| row["kind"] == kind) else {
                return Ok(invalid_contract());
            };
            let snapshot_hash = hash(&Value::Object(project(snapshot, &["kind","profileId","version","config"])))?;
            if snapshots.len() != 4 || snapshot["schemaVersion"] != "runtime-model-profile-snapshot.v1"
                || snapshot["profileId"] != *identity || snapshot["version"] != profile["version"]
                || snapshot["contentHash"] != profile["contentHash"] || snapshot["contentHash"] != snapshot_hash
            {
                return Ok(invalid_contract());
            }
            if snapshot["config"] != runner_profile(execution, kind, simulation) {
                return Ok(failed("UnifiedRuntimeContractError",
                    &format!("runner {kind} profile config does not match profileSnapshot")));
            }
        }
    }
    if manifest["schemaVersion"] != "run-manifest.v1" || plan["schemaVersion"] != "effective-runtime-plan.v1"
        || manifest["runId"] != run_id || manifest["environment"] != environment || plan["environment"] != environment
        || plan["authorityMode"] != "shadow" || manifest["effectiveRuntimePlanId"] != plan["planId"]
        || manifest["effectiveRuntimePlanHash"] != plan["planHash"]
        || manifest["workflowId"] != request["workflowId"] || manifest["workflowVersion"] != request["workflowVersion"]
        || plan["workflowId"] != manifest["workflowId"] || plan["workflowVersion"] != manifest["workflowVersion"]
        || plan["strategySpecHash"] != manifest["strategySpecHash"]
        || profiles.len() != 4 || !checked_hash(manifest, "manifestHash", "createdAt")? || !checked_hash(plan, "planHash", "compiledAt")?
    {
        return Ok(failed("ValidationError", "Unified runtime shadow input failed strict contract validation."));
    }
    for (kind, request_key, manifest_key) in [
        ("fee", "feeProfileId", "feeProfileRef"), ("cost", "costProfileId", "costModelVersion"),
        ("fill", "fillProfileId", "fillModelVersion"), ("execution", "executionProfileId", "executionModelVersion"),
    ] {
        let identity = &request["execution"][request_key];
        if manifest[manifest_key] != *identity {
            return Ok(failed("UnifiedRuntimeContractError",
                &format!("shadow input RunManifest {kind} profile does not match EffectiveRuntimePlan")));
        }
    }
    if !layers.iter().map(|layer| layer["layer"].as_str()).eq(LAYERS.into_iter().map(Some)) {
        return Err(invalid("incomplete Studio runtime shadow layers"));
    }
    let mut artifact = json!({"schemaVersion":"runtime-parity-artifact.v1",
        "artifactId":format!("{run_id}:runtime-parity:{environment}"),
        "runManifestId":run_id, "runManifestHash":manifest["manifestHash"],
        "effectiveRuntimePlanId":plan["planId"], "effectiveRuntimePlanHash":plan["planHash"],
        "parityInputHash":input_hash(manifest, plan)?, "runnerEnvironment":environment, "layers":layers});
    if let Some(preview) = plan.pointer("/specOwnershipPreview/previewHash").filter(|value| !value.is_null()) {
        artifact["specOwnershipPreviewHash"] = preview.clone();
    }
    artifact["artifactHash"] = json!(hash(&artifact)?);
    artifact["capturedAt"] = captured_at.clone();
    Ok(json!({"schemaVersion":"unified-runtime-shadow-result.v1","authorityMode":"shadow","status":"captured","artifact":artifact}))
}

fn failed(error_type: &str, message: &str) -> Value {
    json!({"schemaVersion":"unified-runtime-shadow-result.v1","authorityMode":"shadow","status":"failed",
        "error":{"code":"UNIFIED_RUNTIME_SHADOW_CAPTURE_FAILED","type":error_type,"message":message}})
}

pub(super) fn empty_simulation(request: &Value, run_id: &str, captured_at: &Value,
                              trades: &[Trade<'_>], report: &Value) -> Result<Value> {
    if !trades.is_empty() {
        return Err(invalid("Studio no-signal shadow capture found closed trades"));
    }
    let empty = json!([]);
    let pnl = json!({"tradeMetrics":report["tradeDiagnostics"]["baseline"],"trades":[]});
    let levels = [("native_trace", "Full baseline signal replay trace retained by the runner.", Some(&empty)),
         ("missing", "No retained risk events; absence and incomplete evaluator coverage are not conflated.", None),
         ("native_trace", "Full retained baseline simulated-order trace.", Some(&empty)),
         ("native_trace", "Complete entry and exit fill trace derived from the runner's full closed-trade ledger.", Some(&empty)),
         ("projection", "Position lifecycle is projected from the simulation trade ledger.", Some(&empty)),
         ("native_trace", "Complete closed-trade PnL ledger plus runner aggregate trade metrics.", Some(&pnl))];
    let mut layers = vec![layer("features", "native_trace",
        "Complete canonical feature rows/config from completed workflow feature nodes.", Some(&empty))?];
    for (name, (level, note, payload)) in LAYERS.into_iter().skip(1).zip(levels) {
        layers.push(layer(name, level, note, payload)?);
    }
    capture(request, run_id, captured_at, true, layers)
}

pub(super) fn backtest(request: &Value, run_id: &str, captured_at: &Value, report: &Value,
                       daily_pnl: &[Value], signals: Option<&BacktestSignalEvidence>) -> Result<Value> {
    let empty = json!([]);
    let signal = signals.map_or_else(|| layer("signals", "native_trace", SIGNAL_NOTE, Some(&empty)), BacktestSignalEvidence::layer)?;
    let risk = if signals.is_some_and(|signals| signals.missing_risk) {
        layer("riskDecisions", "missing", "Legacy backtest report does not retain complete risk-decision trace.", None)?
    } else {
        layer("riskDecisions", "native_trace", "Complete retained Backtest risk-decision trace.", Some(&empty))?
    };
    let trades = json!(report["tradeList"].as_array().ok_or_else(|| invalid("missing Studio shadow trade list"))?
        .iter().map(|row| {
            let mut fields = project(row, &["symbol","side","quantity","entryTime","entryPrice","exitTime",
                "exitPrice","exitReason","grossPnl","commission","pnl","riskTrigger","eeRuleId"]);
            fields.retain(|_, value| !value.is_null());
            Value::Object(fields)
        }).collect::<Vec<_>>());
    let mut execution = report["execution"].clone();
    if trades.as_array().is_some_and(Vec::is_empty) {
        // The legacy sum keeps the integer identity when there are no fees.
        execution["commission"] = json!(0);
    }
    let pnl = json!({"execution":execution,"dailyPnl":daily_pnl,"trades":trades});
    let layers = vec![
        layer("features", "native_trace", "Complete canonical feature rows/config from completed workflow feature nodes.", Some(&empty))?,
        signal,
        risk,
        layer("orders", "aggregate_only", "Report exposes aggregate order counts only.", Some(&report["orders"]))?,
        layer("fills", "projection", "Entry and exit values are projected from completed trade records.", Some(&trades))?,
        layer("positions", "projection", "Position lifecycle is projected from completed trade records.", Some(&trades))?,
        layer("pnl", "aggregate_only", "Report aggregates and sampled daily PnL plus completed-trade projection.", Some(&pnl))?,
    ];
    capture(request, run_id, captured_at, false, layers)
}

pub(super) fn empty_simulation_causality(input: &ReportInput, report: &Value) -> Result<Value> {
    let model = input.spec.model_report.as_ref().ok_or_else(|| invalid("missing legacy Studio shadow evidence"))?;
    if !model.signal_events.is_empty() || !model.risk_events.is_empty()
        || model.orders["events"].as_array().is_none_or(|events| !events.is_empty())
        || !input.facts.execution.entries.is_empty() || !input.facts.execution.exits.is_empty()
    {
        return Err(invalid("Studio no-signal shadow capture found execution events"));
    }
    let evidence = &report["accountRuleLedger"];
    if evidence["schemaVersion"] != "simulation-account-rule-evidence.v1"
        || evidence["sources"].as_object().is_none_or(|sources| !sources.is_empty())
        || evidence["coverage"]["advanceCount"].as_u64() != Some(input.facts.execution.bars as u64)
        || evidence["configuration"]["rules"] != json!([])
    {
        return Err(invalid("missing Studio shadow account attestation"));
    }
    let account = json!({"schemaVersion":evidence["schemaVersion"],"scope":evidence["scope"],
        "status":"PASS","crossRunnerParity":false,"deferredRuleCount":0,"dischargedRuleCount":0,
        "retainedObservationCount":0,"missing":[],"reasons":[]});
    let checks = json!({"completeEventPopulation":false,"uniqueSourceOccurrences":true,"riskSourceCoverage":true,
        "riskDecisionsSupported":true,"orderSourceCoverage":true,"admissionClassified":true,"tradeSourceCoverage":true,
        "uniqueTradeEvents":true,"filledEntryConservation":true,"entryIdentityMatches":true,"tradeChronology":true,
        "tradeEconomics":true,"accountRuleEvidence":true});
    Ok(json!({"schemaVersion":"simulation-causal-evidence.v2", "status":"INSUFFICIENT",
        "scope":"INTERNAL_SIMULATION_CAUSAL_ACCOUNTING","source":"native_full_baseline_event_ledgers",
        "crossRunnerParity":false,"checks":checks,
        "counts":{"sourceOccurrences":0,"riskEvents":0,"orderEvents":0,"tradeEvents":0,"riskBlocked":0,
            "nonEntrySignals":0,"filledEntries":0,"notAdmitted":0,"notFilled":0,"rejectedOrders":0},
        "missing":["completeEventPopulation:no_source_occurrences"],"reasons":[],"issueCounts":{"missing":1},
        "accountRuleEvidence":account}))
}
