use serde_json::{Value, json};

use crate::simulation_stress::ai_decision;
use super::number;

fn text<'a>(value: &'a Value, default: &'a str) -> &'a str {
    value.as_str().filter(|value| !value.is_empty()).unwrap_or(default)
}

fn prefer<'a>(first: &'a Value, second: &'a Value) -> &'a Value {
    if first.is_null() { second } else { first }
}

fn evidence(label: &str, value: Value, conclusion: &str, source: &str, threshold: &str) -> Value {
    json!({"label":label,"value":value,"conclusion":conclusion,"source":source,"threshold":threshold})
}

fn frequency(timeframe: &str) -> usize {
    let timeframe = timeframe.strip_prefix("bar_").unwrap_or(timeframe).trim().to_ascii_lowercase();
    let Some((first, rest)) = timeframe.as_bytes().split_last() else { return 30 };
    let Some(value) = std::str::from_utf8(rest).ok().filter(|text| !text.starts_with('0'))
        .and_then(|value| value.parse::<u64>().ok()).filter(|value| *value > 0) else { return 30 };
    let factor = match first { b's' => 1, b'm' => 60, b'h' => 3600, b'd' => 86400, b'w' => 604800, _ => return 30 };
    match value.saturating_mul(factor) { 1..=300 => 100, 301..=3600 => 30, _ => 12 }
}

struct Findings {
    evidence: Vec<Value>,
    failed: Vec<(&'static str, String)>,
    missing: Vec<(&'static str, &'static str)>,
}

impl Findings {
    fn new(base: &Value, mc: &Value) -> Self {
        let timeframe = text(&base["universe"]["timeframe"], text(&base["request"]["timeframe"], "")).trim();
        let target = frequency(timeframe);
        let threshold = if timeframe.is_empty() { format!(">= {target} / year") }
            else { format!(">= {target} / year ({timeframe})") };
        let yearly = number(&base["trades"]["tradesPerYear"]).unwrap_or(0.0);
        let pnl = number(&base["execution"]["totalPnl"]).unwrap_or(0.0);
        let expectancy = number(&mc["reliability"]["expectancyCi"][0]);
        let drawdown = prefer(&mc["drawdown"]["p95MaxDrawdownPct"], &mc["compareMetrics"]["p95MaxDrawdownPct"]);
        let ruin = prefer(&mc["riskOfRuin"]["currentRuinProbability"], &mc["compareMetrics"]["currentRuinProbability"]);
        let dd = number(drawdown);
        let risk = number(ruin);
        let cost = text(&mc["costStress"]["status"], "not_evaluated");
        let regime = text(&mc["marketRegimeStress"]["status"], "not_evaluated");
        let overfit = text(&mc["overfit"]["risk"], text(&mc["compareMetrics"]["overfitRisk"], "unknown"));
        let eligible = |actual: Option<f64>, maximum: f64| match actual {
            None => "not_evaluated",
            Some(value) if value <= maximum => "pass",
            Some(_) => "fail",
        };
        let stress = |status: &str, failure: &str| {
            if status == "resilient" { "pass" } else if status == failure { "fail" } else { "not_evaluated" }
        };
        let mut evidence = vec![
            evidence("Trades / year", json!(yearly), if yearly >= target as f64 {"pass"} else {"warning"}, "report", &threshold),
            evidence("Total PnL", json!(pnl), if pnl > 0.0 {"pass"} else {"fail"}, "report", "> 0"),
            evidence("Expectancy interval", mc["reliability"]["expectancyCi"].clone(),
                expectancy.map_or("not_evaluated", |value| if value > 0.0 {"pass"} else {"fail"}), "monte_carlo", "lower bound > 0"),
            evidence("P95 max drawdown", json!(dd), eligible(dd, 0.25), "monte_carlo", "<= 25%"),
            evidence("Ruin probability", json!(risk), eligible(risk, 0.03), "monte_carlo", "<= 3%"),
            evidence("Cost stress", json!({"status":cost,"worstPnlPct":mc["costStress"]["worstPnlPct"]}),
                stress(cost, "sensitive"), "monte_carlo", "status = resilient"),
            evidence("Market-regime robustness", json!(regime), stress(regime, "fragile"), "monte_carlo", "status = resilient"),
        ];
        if overfit != "unknown" {
            let conclusion = match overfit {"high" => "fail", "medium" => "warning", _ => "pass"};
            evidence.push(self::evidence("Parameter/OOS robustness", json!(overfit), conclusion, "monte_carlo", "risk != high"));
        }
        let mut failed = Vec::new();
        let mut missing = Vec::new();
        if pnl <= 0.0 { failed.push(("TOTAL_PNL_NOT_POSITIVE",format!("总 PnL 为 {pnl:.3}，未形成正收益。"))); }
        match expectancy {
            None => missing.push(("EXPECTANCY_NOT_EVALUATED","缺少 Bootstrap expectancy 区间。")),
            Some(value) if value <= 0.0 => failed.push(("EXPECTANCY_CI_FAILED",format!("Expectancy 区间下界为 {value:.3}，未大于 0。"))),
            _ => (),
        }
        match dd {
            None => missing.push(("DRAWDOWN_NOT_EVALUATED","缺少 P95 最大回撤结果。")),
            Some(value) if value > 0.25 => failed.push(("DRAWDOWN_GATE_FAILED",format!("P95 最大回撤为 {:.3}%，超过 25% 门槛。", value * 100.0))),
            _ => (),
        }
        match risk {
            None => missing.push(("RUIN_NOT_EVALUATED","缺少破产概率结果。")),
            Some(value) if value > 0.03 => failed.push(("RUIN_GATE_FAILED",format!("破产概率为 {:.3}%，超过 3% 门槛。", value * 100.0))),
            _ => (),
        }
        match cost {
            "sensitive" => failed.push(("COST_STRESS_FAILED","成本压力场景下净收益转负。".to_owned())),
            "resilient" => (),
            _ => missing.push(("COST_STRESS_NOT_EVALUATED","成本压力尚未评估。")),
        }
        match regime {
            "fragile" => failed.push(("MARKET_REGIME_GATE_FAILED","日序列区块重采样显示市场状态稳健性不足。".to_owned())),
            "resilient" => (),
            _ => missing.push(("MARKET_REGIME_NOT_EVALUATED","市场状态与日序列稳健性证据不足。")),
        }
        if overfit == "high" { failed.push(("OVERFIT_GATE_FAILED","参数平台、窗口或 OOS 证据显示高过拟合风险。".to_owned())); }
        Self { evidence, failed, missing }
    }
}

struct Outcome {
    status: &'static str,
    action: &'static str,
    headline: &'static str,
    reason: String,
    codes: Vec<&'static str>,
    cta: (&'static str, &'static str),
    parameters: Value,
}

fn select(base: &Value, mc: &Value, findings: &Findings, template: &Value) -> Outcome {
    let extended = || json!({"destination":"backtests","mode":"rolling_oos","minimumTargetTrades":50});
    let run = &base["runId"];
    let topstep = template.is_object();
    if mc["verdict"] == "blocked"
        || matches!(mc["sampleQuality"]["status"].as_str(), Some("insufficient_sample" | "insufficient_batch" | "small_sample"))
        || matches!(mc["batchRobustness"]["sampleQuality"]["status"].as_str(), Some("insufficient_batch" | "blocked")) {
        Outcome {status:"insufficient_evidence",action:"CREATE_EXTENDED_BACKTEST",headline:"MC 证据不足，请创建多窗口/OOS Backtest",
            reason:"当前交易或窗口样本不足，无法确认收益 Edge 是否稳定。".into(),codes:vec!["MC_SAMPLE_INSUFFICIENT"],
            cta:("create_extended_backtest","创建多窗口/OOS Backtest"),parameters:extended()}
    } else if template["status"] == "not_evaluated" {
        Outcome {status:"insufficient_evidence",action:"RERUN_BACKTEST_WITH_TOPSTEP_TEMPLATE",
            headline:"缺少 Topstep 合规证据，请使用 Topstep 模板重新 Backtest",
            reason:"收益 Edge 不能替代账户规则验证；当前报告没有完整的 Topstep 约束结果。".into(),codes:vec!["TEMPLATE_COMPLIANCE_NOT_EVALUATED"],
            cta:("rerun_topstep_backtest","使用 Topstep 模板重新 Backtest"),
            parameters:json!({"destination":"backtests","taskTemplateId":template["templateId"],"sourceRunId":run})}
    } else if template["status"] == "failed" {
        Outcome {status:"blocked",action:"ADJUST_RISK_AND_REBACKTEST",headline:"Topstep 风险约束未通过，请调整后重新 Backtest",
            reason:text(&template["reason"],"策略 Edge 与模板合规必须分别通过。").into(),codes:vec!["TEMPLATE_COMPLIANCE_FAILED"],
            cta:("adjust_risk","调整风险配置"),parameters:json!({"destination":"designer","scope":"riskSpec"})}
    } else if topstep && mc["topstepProgramAnalysis"]["status"] != "completed" {
        Outcome {status:"insufficient_evidence",action:"RUN_BACKTEST_MONTE_CARLO",headline:"缺少 Topstep 全生命周期 MC",
            reason:"必须使用当前 Topstep 模板模拟 Combine、两种 XFA 出金路径以及包含 ProjectX API 的成本和 ROI。".into(),
            codes:vec!["TOPSTEP_LIFECYCLE_MC_NOT_EVALUATED"],cta:("run_backtest_monte_carlo","运行 Topstep 定制 MC"),
            parameters:json!({"destination":"backtests","sourceRunId":run,"profile":"prop_firm_compliance"})}
    } else if !findings.failed.is_empty() {
        let blocked = findings.failed.len() >= 3 || findings.failed.iter().any(|(code, _)|
            matches!(*code,"TOTAL_PNL_NOT_POSITIVE" | "DRAWDOWN_GATE_FAILED" | "RUIN_GATE_FAILED"));
        Outcome {status:if blocked {"blocked"} else {"conditional"},action:"OPTIMIZE_AND_REBACKTEST",
            headline:if blocked {"MC 证据未通过"} else {"MC 证据需要进一步验证"},
            reason:findings.failed.iter().map(|(_, reason)|reason.as_str()).collect::<Vec<_>>().join("；"),
            codes:findings.failed.iter().map(|(code,_)|*code).collect(),cta:("open_designer","打开 Designer 优化"),
            parameters:json!({"destination":"designer","workflowId":base["workflow"]["workflowId"]})}
    } else if !findings.missing.is_empty() {
        Outcome {status:"insufficient_evidence",action:"CREATE_EXTENDED_BACKTEST",headline:"MC 证据不足",
            reason:findings.missing.iter().map(|(_, reason)|*reason).collect::<Vec<_>>().join("；"),
            codes:findings.missing.iter().map(|(code,_)|*code).collect(),cta:("create_extended_backtest","补充数据后重新 Backtest"),
            parameters:extended()}
    } else {
        Outcome {status:"passed",action:"RUN_SIMULATION",headline:"MC 证据通过",
            reason:"总 PnL、Expectancy 区间、成本压力、P95 回撤、破产概率和市场状态稳健性均通过当前门槛。是否继续进入 Simulation 由您决定。".into(),
            codes:vec!["ALL_REQUIRED_MC_GATES_PASSED"],cta:("open_simulation","选择运行 Simulation"),
            parameters:json!({"destination":"simulations","sourceBacktestRunId":run,"sourceBacktestMcAnalysisId":mc["analysisId"]})}
    }
}

pub(super) fn resolve(base: &Value, mc: &Value) -> Value {
    let profitable = number(&base["execution"]["totalPnl"]).is_some_and(|pnl| pnl > 0.0);
    let template_id = text(&base["request"]["taskTemplateId"], "run_template.default");
    let template = if template_id == "run_template.topstep_50k_combine" {
        let status = text(&base["propFirmEvaluation"]["status"], "not_evaluated");
        json!({"templateId":template_id,"status":status,"reason":match status {
            "failed" => "Topstep account rules failed in the observed account path.",
            "passed" => "Topstep account rules passed.",
            _ => "Topstep account-rule evidence is incomplete.",
        }})
    } else {Value::Null};
    let findings = Findings::new(base, mc);
    let outcome = select(base, mc, &findings, &template);
    let conflict = profitable && matches!(mc["verdict"].as_str(), Some("failed" | "stop_and_refactor" | "not_ready"));
    let optimizing = outcome.action == "OPTIMIZE_AND_REBACKTEST";
    json!({"perspective":"backtest_edge","templateId":template_id,"status":outcome.status,"primaryAction":outcome.action,
        "headline":outcome.headline,"primaryReason":outcome.reason,"reasonCodes":outcome.codes,"keyEvidence":findings.evidence,
        "evidenceLevel":"REPORT_AND_MC","sourceConclusions":{
            "report":{"status":"completed","conclusion":if profitable {"historically_profitable"} else {"historically_unprofitable"}},
            "monteCarlo":{"status":"completed","conclusion":mc["verdict"],"analysisId":mc["analysisId"]},
            "aiEvaluation":{"status":"not_run","conclusion":null,"confidenceScore":null,"summary":null,"advisoryOnly":true}},
        "aiEvaluationDecision":ai_decision(outcome.action,usize::from(optimizing),conflict,!optimizing),
        "actionParameters":outcome.parameters,"changeProposal":null,"templateAssessment":template,
        "cta":{"type":outcome.cta.0,"label":outcome.cta.1,"enabled":true}})
}
