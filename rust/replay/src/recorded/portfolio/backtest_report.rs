//! Build the Studio backtest response directly from a settled shared ledger.

use std::collections::BTreeMap;

use chrono::{SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{Market, Plan};
use crate::{Result, invalid, recorded::{
    Side, account::{regular_hours, utc_clock}, sample_indices,
    studio::{PRICE_VERSION, metrics::{Bucket, annualized_growth, mean, moments}},
}};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Envelope {
    batch_id: Option<String>,
    workflow: Value,
    window: Value,
    universe: Value,
    request: Value,
    ee_variant_id: Option<String>,
    fomc_omission_note: Option<String>,
    historical_model: Map<String, Value>,
}

fn stats(bucket: &Bucket, key: &str, value: &str) -> Value {
    let mut report = bucket.report();
    report[key] = json!(value);
    report
}

fn risk_adjusted(returns: &[f64]) -> (f64, f64) {
    let (average, deviation) = moments(returns);
    let downside: Vec<_> = returns.iter().copied().filter(|&value| value < 0.0).collect();
    let (_, downside_deviation) = moments(&downside);
    let adjusted = |dev| if dev > 1e-12 { average / dev * 252.0_f64.sqrt() } else { 0.0 };
    (adjusted(deviation), adjusted(downside_deviation))
}

pub(super) fn build(
    envelope: &Envelope,
    plan: &Plan,
    markets: &[Market<'_>],
    points: usize,
    ledger: &Value,
    mut projection: Value,
    daily_returns: &[f64],
) -> Result<Value> {
    let primary = &markets[0];
    let primary_symbol = primary.source.symbol.as_str();
    if envelope.universe["symbols"] != ledger["symbols"] || envelope.universe["timeframe"] != primary.source.timeframe {
        return Err(invalid("shared backtest report universe differs from the ledger"));
    }
    let all_bars: BTreeMap<_, _> = markets.iter().map(|market| (market.source.symbol.as_str(), &market.bars)).collect();
    let native_trades = ledger["tradeList"].as_array().expect("shared ledger trades");
    let trades = projection["tradeList"].as_array().expect("projected Studio trades");
    let daily_equity = projection["curves"]["dataDayEquity"].as_array().expect("observed data days");
    let events = ledger["events"].as_array().expect("shared ledger events");
    let count = trades.len();
    let sessions = daily_equity.len();
    let ending = ledger["endingCash"].as_f64().expect("settled cash");
    let pnl = ending - plan.initial_cash;
    let fees = ledger["commission"].as_f64().expect("settled commission");
    let drawdown = projection["maxDrawdownPct"].as_f64().expect("marked drawdown");
    let (annualized, annualized_reason) = annualized_growth(plan.initial_cash, ending, sessions);
    let (sharpe, sortino) = risk_adjusted(daily_returns);
    let calmar = annualized.and_then(|annual| {
        let value = if drawdown <= 1e-9 { 0.0 } else { annual / drawdown };
        value.is_finite().then_some(value)
    });
    let req_execution = &envelope.request["execution"];
    let mut execution = json!({"executionPriceVersion":PRICE_VERSION,"metricBasis":projection["dataDayEquityContract"]["observationBasis"],
        "metricVersion":projection["dataDayEquityContract"]["schemaVersion"],"sessionCount":sessions,"annualizationSessions":252,
        "initialCash":plan.initial_cash,"entryRejections":{},"endingEquity":ending,"totalReturn":pnl/plan.initial_cash,
        "annualizedReturn":annualized,"calmarRatio":calmar,"sharpeRatio":sharpe,"sortinoRatio":sortino,"totalPnl":pnl,
        "commissionToPnlRatio":if pnl.abs()<=1e-9 {0.0} else {fees/pnl.abs()},"maxDrawdown":ledger["maxDrawdown"],"maxDrawdownPct":drawdown,
        "commission":fees,"commissionModel":req_execution["commissionModel"],"feeProfileId":req_execution["feeProfileId"],
        "slippage":plan.slippage_ticks,"accountMode":"shared_account","filledEntriesByUtcDate":ledger["filledEntriesByUtcDate"]});
    let mut unavailable = Map::new();
    if let Some(reason) = annualized_reason {
        unavailable.insert("annualizedReturn".into(), json!(reason));
    }
    if calmar.is_none() {
        unavailable.insert("calmarRatio".into(), json!(if annualized.is_none() {"ANNUALIZED_RETURN_UNAVAILABLE"} else {"CALMAR_RATIO_NOT_REPRESENTABLE"}));
    }
    if !unavailable.is_empty() {
        execution["metricUnavailableReasons"] = Value::Object(unavailable);
    }
    if let Some(risk) = ledger.get("accountRisk") {
        execution["accountRisk"] = super::studio_projection::account_risk(risk, events);
    }
    if envelope.fomc_omission_note.is_some() {
        execution["fomcDayFilterApplied"] = json!(false);
    }

    let mut wins = 0;
    let mut profit = 0.0;
    let mut loss = 0.0;
    let mut largest_win: f64 = 0.0;
    let mut largest_loss: f64 = 0.0;
    let mut holding = 0.0;
    let mut exits = BTreeMap::<_, Bucket>::new();
    let mut entry_sessions = [Bucket::default(), Bucket::default()];
    let mut markers: BTreeMap<_, Vec<Value>> = all_bars.keys().map(|&symbol| (symbol, Vec::new())).collect();
    for (raw, trade) in native_trades.iter().zip(trades) {
        let symbol = trade["symbol"].as_str().expect("trade instrument");
        let net = trade["pnl"].as_f64().expect("settled trade PnL");
        if net > 0.0 {
            wins += 1;
            profit += net;
            largest_win = largest_win.max(net);
        } else {
            loss += net;
            largest_loss = largest_loss.min(net);
        }
        holding += trade["holdingSeconds"].as_f64().expect("trade holding interval");
        let long = trade["side"] == "LONG";
        let side = if long { Side::Long } else { Side::Short };
        let reason = trade["exitReason"].as_str().expect("closed trade reason");
        exits.entry(reason).or_default().add(side, net);
        let opened = raw["entryTime"].as_i64().expect("fill clock");
        let series = all_bars[symbol];
        let index = series.binary_search_by_key(&opened, |bar| bar.start)
            .map_err(|_| invalid("shared backtest entry has no observed opening bar"))?;
        entry_sessions[usize::from(!regular_hours(series[index]))].add(side, net);
        markers.get_mut(symbol).expect("traded chart instrument").extend([
            json!({"time":trade["entryTime"],"position":if long {"belowBar"} else {"aboveBar"},
                "color":if long {"#16a34a"} else {"#dc2626"},"shape":if long {"arrowUp"} else {"arrowDown"},
                "text":format!("{} entry",side.position()),"price":trade["entryPrice"],"tradeId":trade["tradeId"]}),
            json!({"time":trade["exitTime"],"position":if long {"aboveBar"} else {"belowBar"},
                "color":"#2563eb","shape":if long {"arrowDown"} else {"arrowUp"},
                "text":format!("exit {net:.2}"),"price":trade["exitPrice"],"tradeId":trade["tradeId"]}),
        ]);
    }
    let trade_stats = json!({"total":count,"initialStopRisk":{"schemaVersion":"initial-stop-risk.v1",
        "basis":"CLOSED_LOT_QUANTITY","state":"UNKNOWN","closedLots":count,"observedLots":0,"unknownLots":count,
        "meanInitialRiskPoints":null,"meanInitialRiskAmount":null,"maxInitialRiskAmount":null,
        "interpretation":"DESCRIPTIVE_NOT_PAIRED_ENTRIES_OR_PORTFOLIO_RISK","includesGapSlippageAndFees":false},
        "tradesPerYear":mean(count as f64*252.0,sessions),"expectancyPerTrade":mean(pnl,count),
        "winRate":mean(wins as f64,count),"winCount":wins,"lossCount":count-wins,"avgWin":mean(profit,wins),"avgLoss":mean(loss,count-wins),
        "avgHoldingSeconds":mean(holding,count),"largestWin":largest_win,"largestLoss":largest_loss,"largestLossPct":largest_loss/plan.initial_cash,
        "profitFactor":if loss < 0.0 {profit / loss.abs()} else {profit},"avgMae":0.0,"avgMfe":0.0,
        "orderRunnerExitProtection":{"planned":0,"filled":0,"fallbackUsed":0,"avgAttempts":0.0,"avgRealizedSlippageTicks":0.0}});
    let exit_engine = json!({"variantId":envelope.ee_variant_id,"triggerCounts":{},
        "exitStats":exits.iter().map(|(key,bucket)| stats(bucket,"exitMethod",key)).collect::<Vec<_>>(),
        "entrySessionStats":(["RTH","ETH"].into_iter().zip(&entry_sessions).map(|(key,bucket)| stats(bucket,"session",key)).collect::<Vec<_>>()),
        "entrySessionDefinition":{"timezone":"America/New_York","rth":"weekdays 09:30-16:00","eth":"all entry times outside RTH"}});

    let quantity = trades.first().and_then(|trade| trade["quantity"].as_f64())
        .or_else(|| req_execution["defaultQuantity"].as_f64()).ok_or_else(|| invalid("shared backtest quantity missing"))?;
    let initial_close = primary.bars[0].close;
    let buy_and_hold: Vec<_> = sample_indices(primary.bars.len(), points).map(|index| {
        let bar = primary.bars[index];
        let value = plan.initial_cash + (bar.close - initial_close) * quantity * primary.source.point_value;
        json!({"time":utc_clock(bar.start),"value":value})
    }).collect();
    let sampled_curve = |name: &str| {
        let sequence = projection["curves"][name].as_array().expect("account curve");
        sample_indices(sequence.len(), points).map(|index| &sequence[index]).collect::<Vec<_>>()
    };
    let mut signal_count = 0;
    let mut entry_count = 0;
    let mut first = None;
    let mut last = None;
    let mut rejected = 0;
    for row in events {
        if row["kind"] == "SIGNAL" {
            let time = row["time"].as_i64().expect("signal clock");
            first.get_or_insert(time);
            last = Some(time);
            signal_count += 1;
            entry_count += usize::from(matches!(row["facts"]["action"].as_str(), Some("BUY" | "SELL")));
        }
        rejected += usize::from(row["kind"] == "ORDER_TERMINAL" && row["facts"]["state"] == "REJECTED");
    }
    let observed = &projection["executionTrace"]["observedBars"];
    let daily_pnl: Vec<_> = daily_equity.iter().map(|row| json!({"date":row["date"],"pnl":row["pnl"]})).collect();
    let primary_markers = markers.remove(primary_symbol).expect("primary chart markers");
    let mut chart_bars = projection["chartBarsBySymbol"].as_object().expect("native bar charts").clone();
    let primary_chart = chart_bars.remove(primary_symbol).expect("primary market chart");
    let mut report = json!({"runId":plan.studio_run_id,"batchId":envelope.batch_id,"workflow":envelope.workflow,
        "window":envelope.window,"universe":envelope.universe,"execution":execution,"exitEngine":exit_engine,
        "signals":{"count":signal_count,"entryCount":entry_count,"exitCount":signal_count-entry_count,"reverseCount":0,
            "unclassifiedCount":0,"evaluatedBars":observed,"firstSignalTime":first.map(utc_clock),"lastSignalTime":last.map(utc_clock),
            "entryRows":projection["forwardEntryRows"]},
        "orders":{"total":ledger["eventCounts"]["ORDER"].as_u64().unwrap_or_default(),
            "filled":ledger["eventCounts"]["FILL"].as_u64().unwrap_or_default(),"rejected":rejected},
        "trades":trade_stats,"tradeList":trades,"request":envelope.request,
        "taskTemplate":{"templateId":envelope.request["taskTemplateId"],"templateVersion":envelope.request["taskTemplateVersion"],
            "templateHash":envelope.request["taskTemplateHash"],"feeProfileId":req_execution["feeProfileId"]},
        "curves":{"equity":sampled_curve("equity"),"buyAndHold":buy_and_hold,"drawdown":sampled_curve("drawdown"),
            "dailyPnl":daily_pnl,"dataDayEquity":daily_equity},
        "chart":{"bars":primary_chart,"markers":primary_markers,"primarySymbol":primary_symbol,"symbols":ledger["symbols"],
            "barsBySymbol":chart_bars,"markersBySymbol":markers},
        "propFirmEvaluation":null,"propFirmMonteCarlo":null,"logs":[],"runtimeParityShadow":null,
        "notes":envelope.fomc_omission_note.iter().collect::<Vec<_>>(),
        "executionTrace":projection["executionTrace"],"dataDayEquityContract":projection["dataDayEquityContract"],
        "generatedAt":Utc::now().to_rfc3339_opts(SecondsFormat::Micros,true)});
    report.as_object_mut().expect("Studio report object").extend(envelope.historical_model.clone());
    for row in report["tradeList"].as_array_mut().expect("Studio trade list") {
        for field in ["mae","mfe","eeRuleId","riskTrigger","initialStopRisk"] {
            row[field] = Value::Null;
        }
        for field in ["entryTime","exitTime"] {
            row[field] = json!(row[field].as_str().expect("trade clock").replace("+00:00","Z"));
        }
    }
    projection["backtestReport"] = report;
    projection["lastPrimaryBarTime"] = json!(utc_clock(primary.bars.last().expect("primary bars").start));
    Ok(projection)
}
