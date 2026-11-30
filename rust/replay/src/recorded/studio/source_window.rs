use chrono::DateTime;
use serde_json::{Value, json};

use crate::{Result, invalid};

use super::{ReportInput, SingleClockReport, Trade};

const NONPOSITIVE: &str = "SOURCE_SCORE_NONPOSITIVE_EQUITY";
const EXHAUSTED: &str = "ACCOUNT_EQUITY_EXHAUSTED";

fn metric(value: &Value, name: &str) -> Result<f64> {
    value[name].as_f64().filter(|number|number.is_finite())
        .ok_or_else(||invalid(format!("invalid source window metric {name}")))
}

pub(super) fn build(input: &ReportInput, recorded: &SingleClockReport, trades: &[Trade<'_>], request: &Value) -> Result<Value> {
    let score = recorded.source_scoring.as_ref().ok_or_else(||invalid("source_scoring_incomplete_window"))?;
    let accounting = recorded.source_accounting.as_ref().ok_or_else(||invalid("source_scoring_report_accounting_missing"))?;
    let initial = metric(&score["baseline"], "equity")?;
    let ending = metric(&score["ending"], "equity")?;
    let fees = metric(score, "windowCommission")?;
    let drawdown = metric(score, "maxDrawdownPct")?;
    let clock = |value:&Value| -> Result<i64> {
        let text = value.as_str().ok_or_else(||invalid("missing source score window clock"))?;
        Ok(DateTime::parse_from_rfc3339(text)?.timestamp())
    };
    let start = &score["baseline"]["timestamp"];
    let end = &score["ending"]["timestamp"];
    let termination = score.get("termination");
    let requested_end = termination.map_or(end, |termination| &termination["requestedEndExclusive"]);
    let years = (clock(requested_end)? - clock(start)?) as f64 / (365.25 * 86_400.0);
    let rows = score["dataDayEquity"].as_array().ok_or_else(||invalid("missing source score data days"))?;
    let assessments = score["closedTradeAttributions"].as_array().ok_or_else(||invalid("missing source score trades"))?;
    let daily = score.get("sourceSessionEvidence");
    let observed = daily.is_some_and(|days| days["schemaVersion"] == "source-session-evidence.v2");
    if daily.is_some_and(|days| days["status"] != if observed { "OBSERVED" } else { "COMPLETE" }) {
        return Err(invalid("source_scoring_report_incomplete_sessions"));
    }
    let nonpositive = daily.and_then(|days| days.get("nonpositiveEquity")).or_else(||rows.iter().find(|row| row["startEquity"].as_f64().is_some_and(|v| v <= 0.0)
        || row["equity"].as_f64().is_some_and(|v| v <= 0.0)));
    let daily_rows = daily.filter(|_|nonpositive.is_none()).and_then(|days|days["sessionReturnObservations"].as_array())
        .map(Vec::as_slice).unwrap_or(&[]);
    let returns = daily_rows.iter().map(|row|metric(row,"return")).collect::<Result<Vec<_>>>()?;
    let mean = if returns.is_empty() {0.0} else {returns.iter().sum::<f64>()/returns.len() as f64};
    let variance = if returns.len()>1 {returns.iter().map(|value|(value-mean).powi(2)).sum::<f64>()/(returns.len()-1) as f64} else {0.0};
    let downside = if returns.is_empty() {0.0} else {returns.iter().map(|value|value.min(0.0).powi(2)).sum::<f64>()/returns.len() as f64};
    let sharpe = (variance>0.0).then(||mean/variance.sqrt()*252.0_f64.sqrt());
    let sortino = (downside>0.0).then(||mean/downside.sqrt()*252.0_f64.sqrt());
    let annual = (nonpositive.is_none() && initial > 0.0 && ending > 0.0 && years > 0.0)
        .then(|| ((ending/initial).ln()/years).exp_m1()).filter(|value| value.is_finite());
    let calmar = annual.filter(|_| drawdown > 0.0).map(|annual| annual/drawdown).filter(|value|value.is_finite());
    let mut unavailable = json!({
        "avgMae":"WINDOW_EXCURSIONS_NOT_RECORDED","avgMfe":"WINDOW_EXCURSIONS_NOT_RECORDED",
        "initialStopRisk":"WINDOW_STOP_RISK_NOT_RECORDED",
        "signalCount":"SOURCE_WINDOW_EVENTS_NOT_RECORDED","orderCount":"SOURCE_WINDOW_EVENTS_NOT_RECORDED",
    });
    if sharpe.is_none() { unavailable["sharpeRatio"] = json!(if daily.is_some() {"INSUFFICIENT_CERTIFIED_RETURN_VARIANCE"} else {"COMPLETE_DAILY_PERIODS_UNVERIFIED"}); }
    if sortino.is_none() { unavailable["sortinoRatio"] = json!(if daily.is_some() {"NO_CERTIFIED_DOWNSIDE_DENOMINATOR"} else {"COMPLETE_DAILY_PERIODS_UNVERIFIED"}); }
    if annual.is_none() { unavailable["annualizedReturn"] = json!(if nonpositive.is_some() {NONPOSITIVE} else {"ANNUALIZED_RETURN_NOT_REPRESENTABLE"}); }
    if calmar.is_none() { unavailable["calmarRatio"] = json!("CALMAR_RATIO_NOT_REPRESENTABLE"); }
    if nonpositive.is_some() {
        for key in ["dailyReturns", "sharpeRatio", "sortinoRatio", "calmarRatio"] { unavailable[key] = json!(NONPOSITIVE); }
    }
    if initial <= 0.0 {
        unavailable["totalReturn"] = json!(NONPOSITIVE);
        unavailable["largestLossPct"] = json!(NONPOSITIVE);
    } else if termination.is_some() {
        unavailable["totalReturn"] = json!(EXHAUSTED);
    }

    let mut net = 0.0;
    let mut profit = 0.0;
    let mut loss = 0.0;
    let mut wins = 0;
    let (mut largest_win, mut largest_loss): (f64, f64) = (0.0, 0.0);
    let mut holding = 0.0;
    for trade in assessments {
        let pnl = metric(trade, "windowPnl")?;
        net += pnl;
        holding += metric(trade, "holdingSeconds")?;
        if pnl > 0.0 {
            wins += 1;
            profit += pnl;
            largest_win = largest_win.max(pnl);
        } else {
            loss += pnl;
            largest_loss = largest_loss.min(pnl);
        }
    }
    let count = assessments.len();
    let losses = count-wins;
    let average = |value: f64, count: usize| if count == 0 {0.0} else {value/count as f64};
    if loss == 0.0 { unavailable["profitFactor"] = json!("NO_LOSS_DENOMINATOR"); }
    let mut trade_metrics = json!({"total":count,"winCount":wins,"lossCount":losses,"winRate":average(wins as f64,count),
        "avgWin":average(profit,wins),"avgLoss":average(loss,losses),"largestWin":largest_win,"largestLoss":largest_loss,
        "largestLossPct":(initial>0.0).then(||largest_loss/initial),"profitFactor":(loss<0.0).then(||profit/-loss),
        "profitFactorStatus":if loss<0.0 {"FINITE"} else if profit>0.0 {"UNBOUNDED"} else {"UNDEFINED"},
        "tradesPerYear":null,"expectancyPerTrade":average(net,count),"avgHoldingSeconds":average(holding,count),
        "avgMae":null,"avgMfe":null,"initialStopRisk":null,"metricBasis":"SOURCE_WINDOW_CLOSED_TRADE_ATTRIBUTIONS"});
    if daily_rows.is_empty() {
        unavailable["tradesPerYear"] = json!("COMPLETE_DAILY_PERIODS_UNVERIFIED");
    } else {
        let intervals = daily_rows.iter().map(|row| Ok((clock(&row["previousCloseTime"])?,clock(&row["closeTime"])?)))
            .collect::<Result<Vec<_>>>()?;
        let mut eligible = 0;
        for trade in assessments {
            let exit = clock(&trade["exitTime"])?;
            if intervals.iter().any(|(previous,close)|*previous<exit && exit<=*close) { eligible += 1; }
        }
        trade_metrics["tradesPerYear"] = json!(eligible as f64*252.0/daily_rows.len() as f64);
        trade_metrics[if observed {"observedDayClosedTradeCount"} else {"completeSessionClosedTradeCount"}] = json!(eligible);
        trade_metrics["tradesPerYearBasis"] = json!(if observed {"OBSERVED_CLOSE_TO_CLOSE_252_DAY_CONVENTION"} else {"CERTIFIED_CLOSE_TO_CLOSE_SUBSET"});
    }

    let pnl = ending - initial;
    let meta = input.spec.backtest_metadata.as_ref().unwrap_or(&Value::Null);
    let mut execution = json!({"initialCash":initial,"endingEquity":ending,"totalPnl":pnl,"netPnl":pnl,
        "totalReturn":score["return"],"annualizedReturn":annual,"sharpeRatio":sharpe,"sortinoRatio":sortino,"calmarRatio":calmar,
        "maxDrawdown":score["maxDrawdown"],"maxDrawdownPct":drawdown,"commission":fees,
        "commissionToPnlRatio":(pnl!=0.0).then(||fees/pnl.abs()),"sessionCount":rows.len(),
        "annualizationBasis":"ELAPSED_CALENDAR_YEAR_365_25_DAYS","metricBasis":"SOURCE_SCORE_OBSERVED_BAR_DATES",
        "metricVersion":"source-window-accounting.v1","metricUnavailableReasons":unavailable,
        "windowObservationStatus":if rows.is_empty() { "WINDOW_HAS_NO_EXPECTED_TRADING_BARS" } else { "OBSERVED" },
        "statisticalPeriodBasis":if observed {"OBSERVED_LOCAL_DAY_CLOSE_TO_CLOSE"} else if daily.is_some() {"CERTIFIED_COMPLETE_SESSION_CLOSE_TO_CLOSE"} else {"COMPLETE_DAILY_PERIODS_UNVERIFIED"},
        "dailyStatisticsSessionCount":daily_rows.len(),"dailyStatisticsAnnualizationSessions":252,
        "dailyStatisticsTimezone":daily.map(|days|&days["timezone"]),"sourceScoreAccounting":score,
        "sourceExecutionAccounting":accounting,"sourceLifecycleInitialCash":input.spec.initial_cash,
        "commissionModel":request["execution"]["commissionModel"],"feeProfileId":request["execution"]["feeProfileId"],
        "slippage":input.spec.slippage_ticks});
    if let Some(day) = nonpositive {
        let mut diagnostic = daily.and_then(|days|days.get("nonpositiveEquity")).cloned()
            .unwrap_or_else(||json!({"date":day["date"],"startEquity":day["startEquity"],"equity":day["equity"]}));
        diagnostic["code"] = json!(if termination.is_some() { EXHAUSTED } else { NONPOSITIVE });
        execution["equityDiagnostic"] = diagnostic;
    }
    let mut window = json!({"startTime":start,"endTime":end,"endExclusive":true,"timezone":"America/New_York"});
    if let Some(termination) = termination {
        execution["termination"] = termination.clone();
        window["requestedEndTime"] = requested_end.clone();
    }
    let mut fields = json!({"runId":input.spec.run_id,"batchId":meta["batchId"],
        "workflow":{"workflowId":request["workflowId"],"workflowVersion":request["workflowVersion"],
            "name":input.spec.workflow["name"],"specHash":meta["specHash"],"auditProvenance":input.spec.workflow["metadata"]["auditProvenance"]},
        "window":window,
        "universe":{"symbols":request["symbols"],"timeframe":request["timeframe"],"timeframes":request["timeframes"]},
        "execution":execution,"trades":trade_metrics,"positionDiagnostics":{
            "openPositions":usize::from(accounting["positionQuantity"].as_f64().is_some_and(|qty|qty>0.0)),
            "positionQuantity":accounting["positionQuantity"],"positionSide":accounting["positionSide"],
            "windowCarryStillOpen":!score["openCarry"].is_null()},
        "signals":{"count":null,"evaluatedBars":score["scoredBars"],"metricStatus":"UNAVAILABLE"},
        "orders":{"total":null,"filled":null,"rejected":null,"metricStatus":"UNAVAILABLE"},
        "exitEngine":{"variantId":meta["eeVariantId"],"metricStatus":"UNAVAILABLE"},
        "request":request,"curves":{"equity":score["equityCurve"],"drawdown":score["drawdownCurve"],
            "dailyPnl":rows.iter().map(|row|json!({"date":row["date"],"pnl":row["pnl"]})).collect::<Vec<_>>(),"dataDayEquity":rows},
        "chart":{},"tradeList":trades.iter().map(|trade| &trade.row).collect::<Vec<_>>(),"logs":[],
        "dataDayEquityContract":{"schemaVersion":"source-score-data-day-equity.v1","status":"OBSERVED",
            "observationBasis":"SOURCE_SCORE_OBSERVED_BAR_DATES","timezone":"America/New_York","sessionCount":rows.len(),
            "observedBarCount":score["scoredBars"],"accountingBasis":"ACTUAL_OPEN_MTM_TO_ACTUAL_CLOSE_MTM",
            "completeExchangeSessions":false,"boundaryDatesMayBePartial":true,"scoreContractHash":score["contractHash"],"initialCash":initial},
        "notes":["tradeList retains full historical lifecycle economics; score statistics use sourceScoreAccounting only.",
            "Observed date segments may be partial; daily risk statistics are unavailable and CAGR uses actual elapsed calendar time.",
            "No terminal liquidation or synthetic boundary trade is created."]});
    super::append_historical_model_fields(&mut fields, meta);
    Ok(fields)
}
