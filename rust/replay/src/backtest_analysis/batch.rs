use std::collections::BTreeSet;

use chrono::{DateTime, NaiveDateTime, Utc};
use serde_json::{Value, json};

use super::{number, paths::{ordered, quantile}};

fn metric(run: &Value, name: &str) -> f64 {
    number(&run["metrics"][name]).unwrap_or(0.0)
}

fn median(runs: &[&Value], key: &str) -> f64 {
    let mut values: Vec<_> = runs.iter().map(|run| metric(run, key)).collect();
    ordered(&mut values);
    quantile(&values, 0.5)
}

fn rounded(value: f64) -> f64 {
    format!("{value:.4}").parse().expect("finite batch statistic")
}

fn owned_or(value: &Value, empty: Value) -> Value {
    let absent = match value { Value::Null => true, Value::Array(items) => items.is_empty(),
        Value::Object(items) => items.is_empty(), Value::String(text) => text.is_empty(),
        Value::Bool(value) => !value, Value::Number(_) => number(value) == Some(0.0) };
    if absent { empty } else { value.clone() }
}

fn parameter_key(run: &Value) -> String {
    json!({"parameters":owned_or(&run["parameters"],json!({})),"exitEngine":owned_or(&run["exitEngine"],json!({})),
        "symbols":owned_or(&run["symbols"],json!([])),"timeframe":run["timeframe"]}).to_string()
}

fn plateau(ranked: &[&Value], return_median: f64) -> Value {
    if ranked.len() < 3 {
        return json!({"status":"not_evaluated","reason":"At least three completed runs are required for a plateau check."});
    }
    let top = ranked[0];
    let best = metric(top, "annualizedReturn");
    let threshold = best - (best.abs() * 0.1).max(0.01);
    let count = ranked.iter().take_while(|run| metric(run, "annualizedReturn") >= threshold).count();
    let all: BTreeSet<_> = ranked.iter().map(|run| parameter_key(run)).collect();
    let near: BTreeSet<_> = ranked[..count].iter().map(|run| parameter_key(run)).collect();
    let gap = best - return_median;
    let fragile = all.len() > 1 && (count <= 1 || gap > (return_median.abs() * 1.5).max(0.15));
    json!({"status":if fragile {"fragile"} else {"stable"},"bestRunId":top["runId"],"bestAnnualizedReturn":best,
        "medianAnnualizedReturn":return_median,"nearBestRunCount":count,"runCount":ranked.len(),
        "uniqueParameterCount":all.len(),"topUniqueParameterCount":near.len(),
        "concentration":rounded(1.0-count as f64/ranked.len() as f64),"gapToMedian":rounded(gap)})
}

fn clock(value: &Value) -> Option<DateTime<Utc>> {
    let value = value.as_str()?;
    DateTime::parse_from_rfc3339(value).map(|time| time.with_timezone(&Utc)).ok()
        .or_else(|| NaiveDateTime::parse_from_str(value,"%Y-%m-%dT%H:%M:%S%.f").ok().map(|time| time.and_utc()))
        .or_else(|| NaiveDateTime::parse_from_str(value,"%Y-%m-%d %H:%M:%S%.f").ok().map(|time| time.and_utc()))
        .or_else(|| chrono::NaiveDate::parse_from_str(value,"%Y-%m-%d").ok().map(|day| day.and_hms_opt(0,0,0).expect("midnight").and_utc()))
}

fn window(runs: &[&Value]) -> Value {
    let mut by_start: Vec<_> = runs.iter().filter_map(|&run| clock(&run["window"]["startTime"]).map(|clock| (clock,run))).collect();
    if by_start.len() < 4 {
        return json!({"status":"not_evaluated","reason":"At least four windowed runs are required for rolling/OOS analysis."});
    }
    by_start.sort_by_key(|(clock, _)| *clock);
    let ordered: Vec<_> = by_start.into_iter().map(|(_,run)|run).collect();
    let (train,oos) = ordered.split_at(ordered.len()/2);
    let training = median(train,"annualizedReturn");
    let outside = median(oos,"annualizedReturn");
    json!({"status":if training > 0.0 && outside < training*0.5 {"fragile"} else {"stable"},
        "trainRunCount":train.len(),"oosRunCount":oos.len(),"trainMedianAnnualizedReturn":training,
        "oosMedianAnnualizedReturn":outside,"decay":rounded(training-outside)})
}

fn combined(component: &Value) -> Value {
    let mut items = Vec::new();
    let mut failed = false;
    let mut limited = false;
    for (source, group) in [("backtest_mc","backtestMc"),("simulation_mc","simulationMc")] {
        for report in component[group].as_array().into_iter().flatten().filter(|item| item.is_object()) {
            let verdict = report["verdict"].as_str().filter(|text| !text.is_empty()).unwrap_or("unknown");
            failed |= matches!(verdict,"failed" | "not_ready" | "blocked");
            limited |= matches!(verdict,"insufficient_evidence" | "watch" | "unknown");
            items.push(json!({"source":source,"sourceRunId":report["sourceRunId"],"analysisId":report["analysisId"],"verdict":report["verdict"]}));
        }
    }
    let verdict = if items.is_empty() {"unknown"} else if failed {"failed"} else if limited {"insufficient_evidence"} else {"passed"};
    json!({"status":if items.is_empty() {"not_evaluated"} else {"evaluated"},"verdict":verdict,"items":items})
}

pub(super) fn evaluate(mut report: Value, run_data: &[Value], metadata: &Value) -> Value {
    let runs: Vec<_> = run_data.iter().filter(|item| item.is_object()).collect();
    let count = runs.len();
    if count < 2 {
        report["verdict"] = json!("blocked");
        report["sampleQuality"] = json!({"status":"insufficient_batch","runCount":count,
            "warnings":["Batch overfit analysis requires at least two completed backtest runs."]});
        report["compareMetrics"] = json!({"status":"blocked","analysisId":report["analysisId"],
            "sampleStatus":"insufficient_batch","runCount":count});
        return report;
    }
    let mut ranked = runs.clone();
    ranked.sort_by(|&a, &b| metric(b,"annualizedReturn").total_cmp(&metric(a,"annualizedReturn")));
    let best = ranked[0];
    let median_return = median(&runs,"annualizedReturn");
    let plateau = plateau(&ranked,median_return);
    let window = window(&runs);
    let combined = combined(&metadata["componentEvidence"]);
    let risk = match (plateau["status"] == "fragile", window["status"] == "fragile", combined["verdict"] == "failed") {
        (true,true,_) => "high",
        (true,_,_) | (_,true,_) | (_,_,true) => "medium",
        _ => "low",
    };
    let verdict = if risk == "high" {"failed"} else if count < 5 || risk == "medium"
        || plateau["status"] == "not_evaluated" || window["status"] == "not_evaluated"
        || (combined["status"] == "evaluated" && combined["verdict"] != "passed") {"insufficient_evidence"}
        else {"passed"};
    let mut recommendations = Vec::new();
    if risk != "low" {
        recommendations.push(json!({"type":"overfit_analysis","severity":risk,
            "title":"Do not promote the single best parameter set without additional OOS evidence",
            "recommendationType":"next_experiment","details":{"plateau":plateau,"window":window}}));
    }
    if combined["status"] != "not_evaluated" && combined["verdict"] != "ready" {
        recommendations.push(json!({"type":"deployment_readiness","severity":"medium",
            "title":"Resolve weaker Backtest MC or Simulation MC evidence before live observation",
            "recommendationType":"next_experiment","details":combined}));
    }
    let sample = if count >= 5 {"usable"} else {"small_batch"};
    let reliability = json!({"bestRunId":best["runId"],"bestAnnualizedReturn":metric(best,"annualizedReturn"),
        "medianAnnualizedReturn":median_return,"bestSharpeRatio":metric(best,"sharpeRatio"),"medianSharpeRatio":median(&runs,"sharpeRatio")});
    let mut compare = reliability.clone();
    compare.as_object_mut().expect("batch evidence object").extend(json!({
        "status":"completed","analysisId":report["analysisId"],"verdict":verdict,"sampleStatus":sample,"runCount":count,
        "overfitRisk":risk,"plateauStatus":plateau["status"],"windowStatus":window["status"],"combinedVerdict":combined["verdict"],
    }).as_object().expect("batch comparison metrics").clone());
    report["verdict"] = json!(verdict);
    report["sampleQuality"] = json!({"status":sample,"runCount":count,"excludedRuns":metadata.get("excludedRuns").cloned().unwrap_or(json!(0)),
        "warnings":if count >= 5 {json!([])} else {json!(["Small batch; plateau and window checks are directional only."])}});
    report["reliability"] = reliability;
    report["overfit"] = json!({"risk":risk,"plateau":plateau,"window":window,"combinedEvidence":combined});
    report["recommendations"] = json!(recommendations);
    report["compareMetrics"] = compare;
    report
}

pub(super) fn integrate(report: &mut Value, batch: &Value, id: &str, metadata: &Value) {
    let compare = &batch["compareMetrics"];
    for key in ["runCount","bestRunId","bestAnnualizedReturn","medianAnnualizedReturn"] {
        report["compareMetrics"][key] = compare[key].clone();
    }
    let overfit = &batch["overfit"];
    report["compareMetrics"]["overfitRisk"] = if overfit["risk"].is_null() {
        compare["overfitRisk"].clone()
    } else {
        overfit["risk"].clone()
    };
    report["overfit"] = overfit.clone();
    report["batchRobustness"] = json!({"integrated":true,"batchId":id,"sampleQuality":batch["sampleQuality"],
        "overfit":overfit,"compareMetrics":compare,"componentEvidence":metadata["componentEvidence"],
        "note":"This is supporting evidence inside Backtest MC and does not produce a separate final decision."});
}

pub(super) fn calculations(report: &Value) -> Value {
    let sample = &report["sampleQuality"];
    let overfit = &report["overfit"];
    let risk = &overfit["risk"];
    json!([{"id":"batch_robustness","name":"参数、窗口与 OOS 稳健性",
        "purpose":"检查最佳参数是否属于稳定平台，以及 OOS 是否明显衰减。",
        "method":{"type":"parameter_plateau_and_rolling_window"},"coverage":{"runCount":sample["runCount"]},
        "result":{"risk":risk,"plateau":owned_or(&overfit["plateau"],json!({})),
            "window":owned_or(&overfit["window"],json!({}))},
        "conclusion":match risk.as_str(){Some("high")=>"fail",Some("medium")=>"warning",_=>"pass"},
        "impact":"该结果并入 Backtest MC，不产生独立用户 verdict。",
        "limitations":sample["warnings"].as_array().map_or(&[][..],Vec::as_slice)}])
}
