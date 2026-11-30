use serde_json::{Value, json};

fn fields(source: &Value, keys: &[&str]) -> Value {
    Value::Object(keys.iter().map(|&key| (key.to_owned(), source[key].clone())).collect())
}

fn collection(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

fn numeric(value: &Value) -> f64 {
    super::number(value).unwrap_or(0.0)
}

pub(super) fn calculations(report: &Value) -> Value {
    let sample = &report["sampleQuality"];
    let status = sample["status"].as_str().unwrap_or("not_evaluated");
    let trade_count = numeric(&sample["tradeCount"]) as usize;
    let warnings = collection(&sample["warnings"]);
    let quality = json!({
        "id":"sample_quality","name":"样本质量","purpose":"判断交易数量和时间样本是否足以支持 Monte Carlo 结论。",
        "method":{"type":"completed_trade_gate"},
        "coverage":{"tradeCount":trade_count,"dailyReturnCount":sample["dailyReturnCount"]},
        "result":{"status":status,"warnings":warnings},
        "conclusion":match status {"insufficient_sample" | "blocked" => "blocked", "small_sample" => "warning", _ => "pass"},
        "impact":"样本不足时不能建议运行 Simulation。","limitations":warnings,
    });
    if report["verdict"] == "blocked" { return json!([quality]); }

    let coverage = json!({"tradeCount":trade_count,"iterations":report["config"]["iterationCount"]});
    let drawdown = &report["drawdown"];
    let reliability = &report["reliability"];
    let regime = &report["marketRegimeStress"];
    let ruin = &report["riskOfRuin"];
    let cost = &report["costStress"];
    let intraday = &report["intradayStopRules"];
    let candidates = collection(&intraday["candidates"]);
    let mut calculation = json!([quality, {
        "id":"trade_reshuffle_drawdown","name":"交易顺序与路径回撤","purpose":"改变同一组交易的先后顺序，估计路径相关的最大回撤范围。",
        "method":{"type":"trade_reshuffle","note":"Total PnL is not compared because reshuffling does not change it."},"coverage":coverage,
        "result":{"observedMaxDrawdownPct":drawdown["originalMaxDrawdownPct"],"p90MaxDrawdownPct":drawdown["p90MaxDrawdownPct"],
            "p95MaxDrawdownPct":drawdown["p95MaxDrawdownPct"],"p99MaxDrawdownPct":drawdown["p99MaxDrawdownPct"]},
        "conclusion":if numeric(&drawdown["p95MaxDrawdownPct"]) > 0.25 {"fail"} else {"pass"},
        "impact":"P95 回撤超过风险限制时阻止进入 Simulation。","limitations":[],
    }, {
        "id":"trade_bootstrap","name":"收益统计稳定性","purpose":"对交易结果有放回抽样，估计 expectancy、Sharpe 和 profit factor 的区间。",
        "method":{"type":"trade_bootstrap_iid"},"coverage":coverage,
        "result":fields(reliability,&["expectancyCi","sharpeCi","profitFactorCi"]),
        "conclusion":if numeric(&reliability["expectancyCi"][0]) <= 0.0 {"fail"} else {"pass"},
        "impact":"Expectancy 置信区间下界不为正时降低 Edge Gate。",
        "limitations":["该项为逐笔 IID bootstrap；日序列相关性由单独的 daily block bootstrap 评估。"],
    }, {
        "id":"daily_block_bootstrap","name":"市场状态与日序列稳健性",
        "purpose":"以连续交易日区块重采样，保留盈利/亏损聚集，测试轻微 regime shift 下的收益与回撤。",
        "method":{"type":regime["method"].as_str().unwrap_or("circular_moving_block_bootstrap"),"blockLength":regime["blockLength"]},
        "coverage":fields(regime,&["dayCount","iterations"]),"result":fields(regime,&["status","totalPnlCi","lossProbability","p95MaxDrawdownPct"]),
        "conclusion":match regime["status"].as_str() {Some("fragile") => "fail",
            None | Some("not_evaluated" | "insufficient_daily_sample") => "not_evaluated", _ => "pass"},
        "impact":"区块路径下收益下界不为正、亏损概率或 P95 回撤超限时，不进入 Simulation。",
        "limitations":collection(&regime["warnings"]),
    }, {
        "id":"risk_of_ruin","name":"破产概率与仓位","purpose":"在不同 quantity 下估计回撤/权益阈值触发概率。",
        "method":{"type":"bootstrap_position_sizing"},"coverage":{"quantityCandidates":collection(&ruin["quantityCandidates"])},
        "result":fields(ruin,&["currentQuantity","currentRuinProbability","recommendedQuantity"]),
        "conclusion":if numeric(&ruin["currentRuinProbability"]) > 0.03 {"fail"} else {"pass"},
        "impact":"破产概率超限时建议降低仓位或阻止进入 Simulation。","limitations":[],
    }, {
        "id":"cost_stress","name":"成本敏感性","purpose":"测试滑点、手续费、延迟和漏单假设对净收益的影响。",
        "method":{"type":"trade_level_cost_matrix"},"coverage":{"scenarioCount":collection(&cost["scenarios"]).len()},
        "result":fields(cost,&["status","breakEvenSlippageTicks","worstPnlPct"]),
        "conclusion":if cost["status"] == "sensitive" {"fail"} else {"pass"},
        "impact":"合理成本压力下净收益为负时要求优化并重新 Backtest。",
        "limitations":["Backtest 为交易级快速模型；订单级漏单、连续 outage 和 exit failure 在 Simulation MC 验证。"],
    }, {
        "id":"intraday_stop_rules","name":"日内风控候选","purpose":"从交易日亏损、连续亏损和交易次数生成可复测的风控候选。",
        "method":{"type":"historical_rule_counterfactual","timezone":intraday["timezone"]},
        "coverage":{"dayCount":intraday["dayCount"],"candidateCount":candidates.len()},
        "result":{"status":intraday["status"],"candidates":candidates},
        "conclusion":if candidates.is_empty() {"not_evaluated"} else {"warning"},
        "impact":"候选只能加入 Simulation 实验，未经 replay 验证不能直接修改 Strategy。","limitations":[],
    }]);
    let risk = &report["compareMetrics"]["overfitRisk"];
    if !risk.is_null() && risk != "unknown" {
        calculation.as_array_mut().expect("analysis calculations array").push(json!({
            "id":"batch_robustness","name":"参数、窗口与 OOS 稳健性",
            "purpose":"把 batch 参数平台和窗口稳定性作为同一 Backtest MC 的证据。",
            "method":{"type":"integrated_batch_evidence"},"coverage":{"runCount":report["compareMetrics"]["runCount"]},
            "result":{"overfitRisk":risk},"conclusion":match risk.as_str(){Some("high")=>"fail",Some("medium")=>"warning",_=>"pass"},
            "impact":"高过拟合风险阻止进入 Simulation。","limitations":[],
        }));
    }
    calculation
}
