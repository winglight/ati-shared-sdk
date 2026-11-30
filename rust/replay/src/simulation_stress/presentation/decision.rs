use serde_json::{Value, json};

struct Outcome {
    status: &'static str,
    action: &'static str,
    headline: &'static str,
    reason: &'static str,
    code: &'static str,
    cta: (&'static str, &'static str),
    parameters: Value,
    domains: usize,
}

fn string<'a>(value: &'a Value, default: &'a str) -> &'a str {
    value.as_str().filter(|text| !text.is_empty()).unwrap_or(default)
}

fn number(value: &Value) -> f64 {
    super::super::number(value, 0.0)
}

struct Gates<'a> {
    verdict: &'a str,
    sample: &'a Value,
    execution: &'a str,
    parameter: &'a str,
    sufficient: bool,
    candidates: usize,
    worst_fill: f64,
}

impl<'a> Gates<'a> {
    fn read(simulation: &Value, stress: &'a Value) -> Self {
        let execution = &stress["executionStress"];
        let parameter = &stress["parameterFragility"];
        let compare = &stress["compareMetrics"];
        let reported = simulation["signalDiagnostics"]["candidateComparisons"].as_array()
            .map_or(0, |rows| rows.iter().filter(|row| row.is_object() && row["comparable"] != false).count());
        let candidates = match number(&parameter["comparableCandidateCount"]) as usize {
            0 => reported,
            count => count,
        };
        let worst = number(&execution["worstScenario"]["fillProbability"]);
        Self {
            verdict: string(&stress["verdict"], ""),
            sample: &stress["sampleQuality"]["status"],
            execution: string(&execution["status"], string(&compare["executionFragility"], "")),
            parameter: string(&parameter["status"], string(&compare["parameterFragility"], "")),
            sufficient: string(&parameter["evidenceStatus"], if candidates >= 2 { "sufficient" } else { "limited" }) == "sufficient",
            candidates,
            worst_fill: if worst == 0.0 { number(&compare["worstStressFillProbability"]) } else { worst },
        }
    }

    fn regressed(&self) -> bool {
        matches!(self.parameter, "fragile" | "stable_but_worse")
    }

    fn evidence(&self) -> Value {
        let parameter_conclusion = match self.parameter {
            "stable" | "improved" if self.sufficient => "pass",
            "not_evaluated" => "not_evaluated",
            _ if !self.sufficient && !self.regressed() => "warning",
            _ => "fail",
        };
        let parameter = if self.parameter != "not_evaluated" && !self.sufficient {
            format!("{} · limited evidence ({} comparable candidate)", self.parameter, self.candidates)
        } else {
            self.parameter.to_owned()
        };
        json!([
            {"label":"Worst stress fill","value":self.worst_fill,"conclusion":if self.worst_fill >= 0.65 {"pass"} else {"fail"},"source":"monte_carlo","threshold":null},
            {"label":"Execution stress","value":self.execution,"conclusion":if self.execution == "resilient" {"pass"} else {"fail"},"source":"monte_carlo","threshold":null},
            {"label":"Parameter stability","value":parameter,"conclusion":parameter_conclusion,"source":"monte_carlo","threshold":null},
        ])
    }

    fn outcome(&self, simulation: &Value, stress: &Value) -> Outcome {
        let run = &simulation["runId"];
        let workflow = &simulation["workflow"];
        if self.sample == "missing_order_events" || self.verdict == "blocked" {
            Outcome {
                status:"failed", action:"FIX_AND_RERUN_SIMULATION",
                headline:"Simulation 事件不完整，请修复后重跑",
                reason:"MC 缺少有效 order events，不能执行真实的执行压力分析。",
                code:"ORDER_EVENTS_MISSING", cta:("view_simulation_issue","查看问题并重跑"),
                parameters:json!({"destination":"simulations","sourceRunId":run}), domains:1,
            }
        } else if matches!(self.verdict, "passed" | "ready") && self.execution == "resilient"
            && matches!(self.parameter, "stable" | "improved") && self.sufficient
        {
            Outcome {
                status:"passed", action:"OBSERVE_IN_PAPER_TRADING_ENVIRONMENT",
                headline:"验证通过，可以进入 Paper 交易环境运行并观察策略",
                reason:"执行、风险和至少两个可比参数候选均通过验证；该结论仅表示可以进行 Paper 观察，不代表实盘授权。",
                code:"EXECUTION_GATE_PASSED", cta:("paper_observation_notice","可以进入 Paper 交易环境运行/观察策略"),
                parameters:json!({"destination":"paper_trading_environment","workflowId":workflow["workflowId"],
                    "workflowVersion":workflow["workflowVersion"],"sourceSimulationRunId":run,
                    "sourceSimulationMcAnalysisId":stress["analysisId"],"runtimeMode":"paper_observation"}), domains:0,
            }
        } else if self.execution == "fragile" || self.worst_fill < 0.65 {
            Outcome {
                status:"blocked", action:"TUNE_EXECUTION_AND_RESIMULATE",
                headline:"执行压力未通过，请调整后重新 Simulation",
                reason:"漏单、延迟、滑点或退出执行在压力路径下超过允许范围。",
                code:"EXECUTION_GATE_FAILED", cta:("prefill_simulation_rerun","调整执行参数并重跑"),
                parameters:json!({"destination":"simulations","sourceRunId":run,"scope":"execution"}),
                domains:1 + usize::from(self.regressed()),
            }
        } else if self.regressed() {
            let (reason, code) = if self.parameter == "stable_but_worse" {
                ("候选配置虽然执行稳定，但收益、Sharpe、Profit Factor、回撤或交易数出现了不可接受的退化。","PARAMETER_PERFORMANCE_REGRESSED")
            } else {
                ("Simulation MC 显示策略行为在相邻参数或扰动路径下不稳定。","PARAMETER_STABILITY_FAILED")
            };
            Outcome {
                status:"blocked", action:"OPTIMIZE_AND_REBACKTEST",
                headline:"候选参数导致性能退化，请优化后重新 Backtest",
                reason, code, cta:("open_designer","打开 Designer 优化"),
                parameters:json!({"destination":"designer","workflowId":workflow["workflowId"]}), domains:1,
            }
        } else if self.parameter == "not_evaluated" || !self.sufficient {
            let (headline, reason, code) = if self.parameter == "not_evaluated" {
                ("参数稳定性尚未评估，请运行候选参数 Sweep",
                 "当前 Simulation 没有候选对比；增加 MC 路径无法补齐参数稳定性证据。","PARAMETER_STABILITY_NOT_EVALUATED")
            } else {
                ("参数方向已有结果，但候选数量不足",
                 "至少需要两个可比候选才能确认参数稳定性；当前结果不能据此进入 Paper 观察。","PARAMETER_STABILITY_EVIDENCE_LIMITED")
            };
            Outcome {
                status:"insufficient_evidence", action:"RUN_SIMULATION_PARAMETER_SWEEP",
                headline, reason, code, cta:("run_suggested_sweep","运行 Suggested Sweep"),
                parameters:json!({"destination":"simulations","sourceRunId":run,"useSuggestedSweep":true}), domains:0,
            }
        } else {
            Outcome {
                status:"insufficient_evidence", action:"RERUN_SIMULATION_WITH_MORE_PATHS",
                headline:"Simulation 结论处于边界，请增加路径后重跑",
                reason:"当前 MC 结果不足以稳定区分通过与失败。",
                code:"SIMULATION_MC_BORDERLINE", cta:("prefill_simulation_rerun","增加路径并重新 Simulation"),
                parameters:json!({"destination":"simulations","sourceRunId":run,"minimumPaths":1000}), domains:0,
            }
        }
    }
}

pub(crate) fn ai_decision(action: &str, domains: usize, conflict: bool, repair_clear: bool) -> Value {
    let change_plan = matches!(action, "OPTIMIZE_AND_REBACKTEST" | "TUNE_EXECUTION_AND_RESIMULATE"
        | "ADJUST_RISK_AND_REBACKTEST" | "ADJUST_RISK_AND_RESIMULATE");
    if conflict || domains > 1 || change_plan || !repair_clear {
        let mut codes = Vec::new();
        if conflict {
            codes.push("EVIDENCE_CONFLICT");
        }
        if domains > 1 {
            codes.push("MULTIPLE_FAILURE_DOMAINS");
        }
        if !repair_clear {
            codes.push("REPAIR_LEVEL_UNCLEAR");
        }
        if change_plan {
            codes.push("CHANGE_PLAN_REQUIRED");
        }
        json!({"status":"RECOMMENDED","executionStatus":"NOT_RUN","headline":"建议执行 AI Evaluation",
            "reason":"AI 可用于解释失败层级和生成修改草案，但不替代 MC 证据，也不阻止用户自行选择下一步。",
            "reasonCodes":codes,"purpose":"区分问题层级，生成最小修改方案，并明确修改后应重新运行的任务。",
            "expectedOutputs":["问题归类","最小 change proposal","具体复测计划"],"blocking":false,
            "cta":{"visible":true,"label":"运行 AI 诊断","creditEstimate":null}})
    } else if matches!(action, "RUN_SIMULATION" | "OBSERVE_IN_PAPER_TRADING_ENVIRONMENT" | "FIX_AND_RERUN_BACKTEST"
        | "FIX_AND_RERUN_SIMULATION" | "RETIRE_STRATEGY" | "CREATE_EXTENDED_BACKTEST"
        | "RERUN_SIMULATION_WITH_MORE_PATHS" | "RUN_SIMULATION_PARAMETER_SWEEP") {
        json!({"status":"NOT_NEEDED","executionStatus":"NOT_RUN","headline":"当前不需要 AI Evaluation",
            "reason":"Report 与 MC 已经给出一致且可直接执行的行动，没有需要 AI 归因的证据冲突。",
            "reasonCodes":["ACTION_CLEAR","NO_EVIDENCE_CONFLICT"],"purpose":null,"expectedOutputs":[],
            "blocking":false,"cta":{"visible":false,"label":null,"creditEstimate":null}})
    } else {
        json!({"status":"OPTIONAL","executionStatus":"NOT_RUN","headline":"AI Evaluation 可选",
            "reason":"当前行动已经确定；如需自然语言解释或修改草案，可以按需运行 AI Evaluation。",
            "reasonCodes":["ACTION_CLEAR","EXPLANATION_OPTIONAL"],"purpose":"解释证据并生成受约束的修改草案。",
            "expectedOutputs":["原因解释","可选 change proposal"],"blocking":false,
            "cta":{"visible":false,"label":"运行可选 AI 分析","creditEstimate":null}})
    }
}

pub(in crate::simulation_stress) fn final_decision(simulation: &Value, stress: &Value) -> Value {
    let gates = Gates::read(simulation, stress);
    let outcome = gates.outcome(simulation, stress);
    let baseline = string(&simulation["verdict"], "watch");
    let conflict = baseline == "ready" && matches!(gates.verdict, "failed" | "not_ready" | "blocked");
    let passed = outcome.status == "passed";
    let mut codes = vec![outcome.code];
    if passed {
        codes.push("STABILITY_GATE_PASSED");
    }
    json!({
        "perspective":"simulation_execution",
        "templateId":string(&simulation["template"]["taskTemplateId"], "run_template.default"),
        "status":outcome.status,"primaryAction":outcome.action,"headline":outcome.headline,
        "primaryReason":outcome.reason,"reasonCodes":codes,"keyEvidence":gates.evidence(),"evidenceLevel":"REPORT_AND_MC",
        "sourceConclusions":{"report":{"status":"completed","conclusion":baseline},
            "monteCarlo":{"status":"completed","conclusion":stress["verdict"],"analysisId":stress["analysisId"]},
            "aiEvaluation":{"status":"not_run","conclusion":null,"confidenceScore":null,"summary":null,"advisoryOnly":true}},
        "aiEvaluationDecision":ai_decision(outcome.action,outcome.domains,conflict,outcome.domains<=1),
        "actionParameters":outcome.parameters,"changeProposal":null,"templateAssessment":null,
        "cta":{"type":outcome.cta.0,"label":outcome.cta.1,"enabled":!passed},
    })
}
