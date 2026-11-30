use serde_json::{Value, json};

mod decision;
pub(super) use decision::final_decision;
pub(crate) use decision::ai_decision;

fn fields(value: &Value, keys: &[&str]) -> Value {
    Value::Object(keys.iter().map(|&key| (key.into(), value[key].clone())).collect())
}

fn array_or_empty(value: &Value) -> Value {
    value.as_array().map_or_else(|| json!([]), |items| json!(items))
}

pub(super) fn calculations(report: &Value) -> Value {
    let sample = &report["sampleQuality"];
    let warnings = array_or_empty(&sample["warnings"]);
    let mut quality = json!({
        "id":"simulation_event_quality","name":"Simulation 事件完整性",
        "method":{"type":"event_availability_gate"},
        "result":{"status":sample["status"],"warnings":warnings},"limitations":warnings,
    });
    if report["verdict"] == "blocked" {
        quality["purpose"] = json!("确认原生成交模型证据足以支持执行压力计算。");
        quality["coverage"] = fields(sample, &["orderEventCount", "validSummaryCount", "missingSummaryCount", "invalidSummaryCount"]);
        quality["conclusion"] = json!("blocked");
        quality["impact"] = json!("补齐原生成交模型证据后才能评估执行压力。");
        return json!([quality]);
    }
    quality["purpose"] = json!("确认 MC 使用了持久化 signal、risk 和 order events。");
    quality["coverage"] = fields(sample, &["signalEventCount", "riskEventCount", "orderEventCount"]);
    quality["conclusion"] = json!(if sample["status"] == "missing_order_events" { "blocked" } else { "pass" });
    quality["impact"] = json!("缺少 order events 时要求修复并重新 Simulation。");

    let execution = &report["executionStress"];
    let worst = &execution["worstScenario"];
    let risk = &report["riskRuleStress"];
    let parameter = &report["parameterFragility"];
    let parameter_conclusion = match parameter["status"].as_str() {
        Some("fragile" | "stable_but_worse") => "fail",
        Some("not_evaluated") => "not_evaluated",
        _ if parameter["evidenceStatus"] != "sufficient" => "warning",
        _ => "pass",
    };
    json!([quality, {
        "id":"execution_stress","name":"成交与执行压力","purpose":"测试滑点、手续费、延迟和 fill failure 对订单执行的影响。",
        "method":{"type":"order_event_stress_matrix"},
        "coverage":{"scenarioCount":execution["scenarios"].as_array().map_or(0, Vec::len)},
        "result":{"status":execution["status"],"worstFillProbability":worst["fillProbability"],"worstExpectedSlippage":worst["expectedSlippage"]},
        "conclusion":if execution["status"] == "fragile" {"fail"} else {"pass"},
        "impact":"执行脆弱时要求调整 execution 后重新 Simulation。","limitations":[],
    }, {
        "id":"risk_rule_stress","name":"风险规则压力","purpose":"汇总 allow/degrade/block，并生成可验证的 Risk 候选。",
        "method":{"type":"risk_event_counterfactual"},"coverage":{"evaluatedEvents":risk["evaluatedEvents"]},
        "result":{"allowed":risk["allowed"],"degraded":risk["degraded"],"blocked":risk["blocked"],"candidates":array_or_empty(&risk["candidates"])},
        "conclusion":if super::number(&risk["blocked"], 0.0) > 0.0 || super::number(&risk["degraded"], 0.0) > 0.0 {"warning"} else {"pass"},
        "impact":"风险拒绝过高时调整 Risk/Exit 配置并重新验证。","limitations":[],
    }, {
        "id":"parameter_fragility","name":"参数与行为稳定性",
        "purpose":"同时比较候选的 PnL、Sharpe、Profit Factor、期望值、最大回撤、交易数和执行行为。",
        "method":{"type":"candidate_performance_and_behavior_gates"},
        "coverage":fields(parameter, &["candidateCount", "comparableCandidateCount", "evidenceStatus"]),
        "result":{"status":parameter["status"],"performanceGateResults":array_or_empty(&parameter["performanceGateResults"]),
            "eventMetrics":parameter["eventMetrics"].as_object().map_or_else(|| json!({}), |metrics| json!(metrics))},
        "conclusion":parameter_conclusion,
        "impact":"性能退化或行为脆弱时返回 Designer；可比候选少于两个时继续 Sweep，不得放行。","limitations":[],
    }])
}
