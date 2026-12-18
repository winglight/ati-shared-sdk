use std::collections::{BTreeMap, BTreeSet};

use super::super::{CLOSED, CLOSED_PLAIN, CLOSED_SNAKE_CASE, EXPLICIT_END, HORIZONS, PREPARED_SOURCE, Side, sample_indices};
use super::utc_z;
use serde::Serialize;
use serde_json::{Value, json};

use super::{
    PRICE_VERSION, ReportInput, ReportReplay, Trade, decorate,
    metrics::{DAY_BASIS, DAY_VERSION, Data, MARKET_ZONE, mean, moments},
    trace, utc_clock,
};
use crate::Result;

#[derive(Serialize)]
pub(super) struct Report {
    #[serde(flatten)]
    pub(super) fields: serde_json::Map<String, Value>,
    curves: Curves,
    chart: Chart,
}

impl Report {
    pub(super) fn attach_shadow(&mut self, request: &Value, input: &ReportInput) -> Result<()> {
        let report = json!({"execution":self.fields["execution"],"orders":self.fields["orders"],"tradeList":self.fields["tradeList"]});
        let signals = match &input.replay {
            ReportReplay::SingleClock(replay) => replay.backtest_signal_evidence.as_ref(),
            _ => None,
        };
        let capture = super::shadow::backtest(request, &input.spec.run_id, &self.fields["generatedAt"],
            &report, &self.curves.daily_pnl, signals)?;
        self.fields.insert("runtimeParityShadow".into(), capture);
        Ok(())
    }

    pub(super) fn inline_baseline(&self, input: &ReportInput, data: &Data, trades: &[Trade<'_>]) -> crate::backtest_analysis::Baseline {
        use crate::backtest_analysis::{Baseline, Trade as AnalysisTrade, number};

        // Match the fields persisted in the Studio summary that owns the MC input.
        let report = Value::Object(["runId", "request", "workflow", "universe", "execution", "trades"]
            .into_iter().filter_map(|key| self.fields.get(key).map(|value| (key.to_owned(), value.clone()))).collect());
        let execution = &report["execution"];
        let submitted = &report["request"]["execution"];
        let point = number(&execution["pointValue"]).filter(|value| *value != 0.0)
            .or_else(|| number(&submitted["pointValue"])).unwrap_or(1.0);
        let tick = number(&execution["tickValue"])
            .unwrap_or_else(|| number(&submitted["slippageModel"]["tickSize"]).unwrap_or(0.25) * point);
        let equity_curve = if report["request"]["taskTemplateSnapshot"]["category"] == "prop_firm" {
            let daily: BTreeMap<_, _> = self.curves.equity.iter().map(|point| {
                let time = chrono::DateTime::parse_from_rfc3339(&point.time).expect("native report equity timestamp");
                (time.with_timezone(&chrono_tz::America::New_York).date_naive(), point.value)
            }).collect();
            daily.into_iter().map(|(day,value)|json!({"time":day.to_string(),"value":value})).collect()
        } else { Vec::new() };
        Baseline {
            report, initial_cash:input.spec.initial_cash,current_quantity:input.spec.quantity,
            commission:data.fees,tick_value:if tick > 0.0 {tick} else {1.0},
            daily_pnl:self.curves.daily_pnl.clone(),
            equity_curve,
            trades:trades.iter().map(|trade| AnalysisTrade {
                quantity:trade.row["quantity"].as_f64().expect("settled trade quantity"),pnl:trade.exit.net,
                entry_time:Some(utc_clock(trade.fill.time)),exit_time:Some(utc_clock(trade.exit.time)),
                new_york_day:Some(super::super::account::date(trade.exit.settlement_day)),
            }).collect(),
        }
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct Curves {
    equity: Vec<Point>,
    buy_and_hold: Vec<Point>,
    drawdown: Vec<Point>,
    daily_pnl: Vec<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    data_day_equity: Option<Vec<Value>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    session_equity: Option<Vec<Value>>,
}

#[derive(Serialize)]
struct Point {
    time: String,
    value: f64,
}

#[derive(Serialize)]
struct Chart {
    bars: Vec<ChartRow>,
    markers: Vec<Value>,
}

#[derive(Serialize)]
#[serde(untagged)]
enum ChartRow {
    Prepared(ChartBar),
    Uploaded(Value),
}

#[derive(Serialize)]
struct ChartBar {
    timestamp: String,
    symbol: String,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    timeframe: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    time: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    end: Option<String>,
    #[serde(rename = "isClosed", skip_serializing_if = "Option::is_none")]
    camel_closed: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    is_closed: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    closed: Option<bool>,
    #[serde(flatten, skip_serializing_if = "Option::is_none")]
    daily_evidence: Option<Box<super::super::single_clock::daily_clock::Evidence>>,
    #[serde(flatten, skip_serializing_if = "Option::is_none")]
    fields: Option<serde_json::Map<String, Value>>,
}

fn entry_marker(time: i64, side: Side, price: f64) -> Value {
    let buy = side == Side::Long;
    json!({"time":utc_clock(time),"position":if buy {"belowBar"} else {"aboveBar"},
        "color":if buy {"#16a34a"} else {"#dc2626"},"shape":if buy {"arrowUp"} else {"arrowDown"},
        "text":format!("{} entry",side.position()),"price":price})
}

pub(super) fn build(
    input: &ReportInput,
    trades: &[Trade<'_>],
    data: &Data,
    request: &Value,
    window: Value,
) -> Result<Report> {
    let native = &input.facts.execution;
    let total_pnl = data.ending - input.spec.initial_cash;
    let (avg, dev) = moments(&data.returns);
    let downside: Vec<_> = data
        .returns
        .iter()
        .copied()
        .filter(|&value| value < 0.0)
        .collect();
    let (_, downside_dev) = moments(&downside);
    let adjusted = |deviation| {
        if deviation > 1e-12 {
            (avg / deviation) * input.spec.annual_days().sqrt()
        } else {
            0.0
        }
    };
    let calmar = data.annualized.and_then(|annual| {
        let value = if native.max_drawdown_pct <= 1e-9 {
            0.0
        } else {
            annual / native.max_drawdown_pct
        };
        value.is_finite().then_some(value)
    });
    let metric_basis = if input.spec.crypto_market.is_some() || data.research_session {
        data.day_contract["observationBasis"].as_str().unwrap_or("frozen_exchange_sessions")
    } else { DAY_BASIS };
    let metric_version = data.day_contract["schemaVersion"].as_str().unwrap_or(DAY_VERSION);
    let mut execution = json!({"executionPriceVersion":PRICE_VERSION,"metricBasis":metric_basis,"metricVersion":metric_version,
        "sessionCount":data.days.len(),"annualizationSessions":input.spec.annual_days() as u64,"initialCash":input.spec.initial_cash,"entryRejections":{},"endingEquity":data.ending,
        "totalReturn":total_pnl/input.spec.initial_cash,"annualizedReturn":data.annualized,"calmarRatio":calmar,"sharpeRatio":adjusted(dev),"sortinoRatio":adjusted(downside_dev),
        "totalPnl":total_pnl,"commissionToPnlRatio":if total_pnl.abs()>1e-9 {data.fees/total_pnl.abs()} else {0.0},
        "maxDrawdown":native.max_drawdown,"maxDrawdownPct":native.max_drawdown_pct,"commission":data.fees,
        "commissionModel":request["execution"]["commissionModel"],"feeProfileId":request["execution"]["feeProfileId"],"slippage":input.spec.slippage_ticks});
    if let ReportReplay::SingleClock(report) = &input.replay && let Some(accounting) = &report.source_accounting {
        execution["sourceExecutionAccounting"] = accounting.clone();
    }
    if request["execution"]["strategyEntryGeometry"]["matchingTimeframe"] == "1m" {
        execution["decisionTimeframe"] = request["timeframe"].clone();
        execution["matchingTimeframe"] = json!("1m");
    }
    let mut unavailable = serde_json::Map::new();
    if let Some(reason) = data.annualized_reason {
        unavailable.insert("annualizedReturn".into(), json!(reason));
    }
    if calmar.is_none() {
        unavailable.insert(
            "calmarRatio".into(),
            json!(if data.annualized.is_none() {
                "ANNUALIZED_RETURN_UNAVAILABLE"
            } else {
                "CALMAR_RATIO_NOT_REPRESENTABLE"
            }),
        );
    }
    if !unavailable.is_empty() {
        execution["metricUnavailableReasons"] = json!(unavailable);
    }

    let count = trades.len();
    let risk: Vec<_> = trades.iter().filter_map(|trade| {
        let risk = &trade.row["initialStopRisk"];
        let quantity = trade.row["quantity"].as_f64().filter(|quantity| *quantity > 0.0)?;
        let points = risk["initialRiskPoints"].as_f64().filter(|points| *points > 0.0)?;
        let amount = risk["initialRiskAmount"].as_f64().filter(|amount| *amount > 0.0)?;
        Some((quantity, points, amount))
    }).collect();
    let observed = risk.len();
    let settled_quantity: f64 = risk.iter().map(|&(quantity, _, _)| quantity).sum();
    let weighted_risk: f64 = risk.iter().map(|&(quantity, points, _)| quantity * points).sum();
    let total_amount: f64 = risk.iter().map(|&(_, _, amount)| amount).sum();
    let risk_summary = json!({"schemaVersion":"initial-stop-risk.v1","basis":"CLOSED_LOT_QUANTITY","state":if observed == 0 {"UNKNOWN"} else if observed == count {"COMPLETE"} else {"PARTIAL"},
        "closedLots":count,"observedLots":observed,"unknownLots":count-observed,"meanInitialRiskPoints":(settled_quantity>0.0).then(||weighted_risk/settled_quantity),
        "meanInitialRiskAmount":(observed>0).then(||mean(total_amount,observed)),"maxInitialRiskAmount":risk.into_iter().map(|(_, _, amount)|amount).reduce(f64::max),
        "interpretation":"DESCRIPTIVE_NOT_PAIRED_ENTRIES_OR_PORTFOLIO_RISK","includesGapSlippageAndFees":false});
    let profit: f64 = data.wins.iter().sum();
    let loss: f64 = data.losses.iter().sum();
    let largest_loss = data
        .losses
        .iter()
        .copied()
        .min_by(f64::total_cmp)
        .unwrap_or_default();
    let summary = json!({"total":count,"initialStopRisk":risk_summary,"tradesPerYear":count as f64*input.spec.annual_days()/data.days.len() as f64,
        "expectancyPerTrade":mean(total_pnl,count),"winRate":mean(data.wins.len() as f64,count),"winCount":data.wins.len(),"lossCount":data.losses.len(),
        "avgWin":mean(profit,data.wins.len()),"avgLoss":mean(loss,data.losses.len()),
        "avgHoldingSeconds":mean(trades.iter().map(|trade|(trade.exit.time-trade.fill.time) as f64).sum(),count),
        "largestWin":data.wins.iter().copied().reduce(f64::max).unwrap_or_default(),"largestLoss":largest_loss,"largestLossPct":largest_loss/input.spec.initial_cash,
        "profitFactor":if loss<0.0 {profit/loss.abs()} else {profit},"avgMae":mean(trades.iter().map(|t|t.exit.mae).sum(),count),
        "avgMfe":mean(trades.iter().map(|t|t.exit.mfe).sum(),count),
        "orderRunnerExitProtection":{"planned":0,"filled":0,"fallbackUsed":0,"avgAttempts":0.0,"avgRealizedSlippageTicks":0.0}});

    let mut markers = Vec::with_capacity(count * 2);
    let mut marked_entries = BTreeSet::new();
    for trade in trades {
        let buy = trade.fill.side.action() == "BUY";
        if marked_entries.insert((trade.fill.source,trade.fill.source_occurrence)) {
            markers.push(entry_marker(trade.fill.time, trade.fill.side, trade.fill.price));
        }
        markers.push(json!({"time":utc_clock(trade.exit.time),"position":if buy{"aboveBar"}else{"belowBar"},"color":"#2563eb",
            "shape":if buy{"arrowDown"}else{"arrowUp"},"text":format!("exit {:.2}",trade.exit.net),"price":trade.exit.price,"tradeId":trade.row["tradeId"]}));
    }
    if let ReportReplay::SingleClock(report) = &input.replay {
        for entry in &report.open_entries {
            if marked_entries.insert((entry.source, entry.occurrence)) {
                markers.push(entry_marker(entry.filled_at, entry.side, entry.price));
            }
        }
        let mut rejection_counts = BTreeMap::new();
        for rejection in &report.entry_rejections {
            let text = format!("Entry blocked: {}", rejection.reason);
            *rejection_counts.entry(text.clone()).or_insert(0) += 1;
            let (position, color, shape) = match rejection.sizing_side {
                Some(side) if side.action() == "BUY" => ("belowBar", "#16a34a", "arrowUp"),
                Some(_) => ("aboveBar", "#dc2626", "arrowDown"),
                None => ("aboveBar", "#dc2626", "square"),
            };
            markers.push(json!({"time":utc_clock(rejection.time),"position":position,"color":color,
                "shape":shape,"text":text,"price":rejection.price}));
        }
        for &(time, reason) in &report.session_entry_cancellations {
            markers.push(json!({"time":utc_clock(time),"position":"aboveBar","color":"#dc2626",
                "shape":"square","text":format!("Pending entry cancelled: {reason}")}));
        }
        if !rejection_counts.is_empty() || !report.session_entry_cancellations.is_empty() {
            markers.sort_by_cached_key(|marker| marker["time"].as_str().unwrap_or_default().to_owned());
            execution["entryRejections"] = json!(rejection_counts);
        }
        if !report.open_entries.is_empty() {
            markers.sort_by_cached_key(|marker| marker["time"].as_str().unwrap_or_default().to_owned());
        }
    }
    if !request["execution"]["entryCapacitySpec"].is_null() {
        markers.sort_by_cached_key(|marker| marker["time"].as_str().unwrap_or_default().to_owned());
    }
    let (mut equity, mut drawdown) = (Vec::new(), Vec::new());
    let points = input.display.as_ref().map_or(5000, |display| display.points);
    for index in sample_indices(native.extrema.len(), points) {
        let (epoch, value, drop) = native.extrema[index];
        let time = utc_clock(epoch);
        equity.push(Point { time: time.clone(), value });
        drawdown.push(Point { time, value: drop });
    }
    let use_session_pnl = !data.research_session || data.day_contract["overnightAllowed"] == true || data.days.iter().any(|row| {
        row["sessionOpen"].as_str().and_then(|stamp|stamp.get(..10)) != row["date"].as_str()
    });
    let daily_pnl = if use_session_pnl { data
        .days
        .iter()
        .map(|row| json!({"date":row["date"],"pnl":row["pnl"]}))
        .collect::<Vec<_>>() } else {data.civil_day_pnl.clone()};
    let mut chart = Vec::new();
    let mut buy_and_hold = Vec::new();
    let mut entry_rows = Vec::new();
    let uploaded_chart = if request["dataSource"]["type"] == "uploaded_dataset" {
        let rows = request["dataSource"]["bars"].as_array().ok_or_else(|| crate::invalid("missing uploaded chart rows"))?;
        let rows = rows.iter().map(|row| {
            let label = row["timestamp"].as_str().ok_or_else(|| crate::invalid("missing uploaded chart timestamp"))?;
            Ok::<_, Box<dyn std::error::Error>>((chrono::DateTime::parse_from_rfc3339(label)?.timestamp(), row))
        }).collect::<Result<BTreeMap<_, _>>>()?;
        Some(rows)
    } else {
        None
    };
    let comparison_quantity = trades.iter().find_map(|trade| trade.row["quantity"].as_f64().filter(|quantity| *quantity > 0.0))
        .unwrap_or(input.spec.quantity);
    if let Some(display) = &input.display {
        let initial = display.sampled.first().expect("validated chart");
        for index in sample_indices(display.sampled.len(), display.points) {
            let bar = &display.sampled[index];
            let stamp = utc_z(bar.start);
            let local_single_clock = matches!(input.replay, ReportReplay::SingleClock(_))
                && bar.source_flags & PREPARED_SOURCE == 0;
            let closed = bar.source_flags & CLOSED != 0;
            let row = if let Some(uploaded) = &uploaded_chart {
                ChartRow::Uploaded(uploaded.get(&bar.start).copied()
                    .ok_or_else(|| crate::invalid("uploaded bar missing from the original request"))?.clone())
            } else { ChartRow::Prepared(ChartBar {
                time: (!local_single_clock).then(|| stamp.clone()),
                timestamp: stamp, symbol: input.spec.symbol().to_owned(), open: bar.open, high: bar.high, low: bar.low,
                close: bar.close, volume: bar.volume,
                timeframe: local_single_clock.then(|| request["timeframe"].as_str().expect("validated timeframe").to_owned()),
                end: (bar.source_flags & EXPLICIT_END != 0).then(|| utc_z(bar.end)),
                camel_closed: (closed && !local_single_clock).then_some(true),
                is_closed: ((closed && local_single_clock) || bar.source_flags & CLOSED_SNAKE_CASE != 0).then_some(true),
                closed: (bar.source_flags & CLOSED_PLAIN != 0).then_some(true),
                daily_evidence: display.daily_sampled.get(&bar.start).cloned(),
                fields: display.fields_sampled.get(&bar.start).cloned(),
            }) };
            chart.push(row);
            buy_and_hold.push(Point { time: utc_clock(bar.start),
                value: input.spec.initial_cash + (bar.close - initial.close) * comparison_quantity * input.spec.point_value });
        }
        for trade in trades {
            let closes = if display.virtual_windows || !display.daily_sampled.is_empty() {
                let Ok(index) = display.sampled.binary_search_by_key(&trade.fill.time, |bar|bar.start) else {
                    continue;
                };
                HORIZONS.map(|offset| display.sampled.get(index + offset).map(|bar| bar.close))
            } else {
                let Some(&closes) = display.closes.get(&trade.fill.index) else {
                    continue;
                };
                closes
            };
            let horizons: Vec<_> = HORIZONS.into_iter().zip(closes).map(|(horizon, close)| {
                let pnl = close.map(|close| trade.fill.side.direction() * (close - trade.fill.price));
                json!({"horizonBars":horizon,"pnl":pnl,"pnlPercent":pnl.map(|pnl|pnl/trade.fill.price*100.0)})
            }).collect();
            entry_rows.push(json!({"tradeId":trade.row["tradeId"],"timestamp":trade.row["entryTime"],
                "side":trade.row["side"],"entryPrice":trade.fill.price,"holdingSeconds":trade.row["holdingSeconds"],
                "horizons":horizons}));
        }
    }
    let (signal_count, entries, exits, unclassified, first, last) = match &input.replay {
        ReportReplay::MarketMomentum { decisions, .. } => (
            decisions.len(), decisions.len(), 0, 0,
            decisions.first().map(|decision| decision.time),
            decisions.last().map(|decision| decision.time),
        ),
        ReportReplay::SingleClock(report) => (
            report.signals.bars, report.signals.buys + report.signals.sells, report.signals.exits,
            report.signals.unclassified, report.signals.first, report.signals.last,
        ),
    };
    let metadata = input.spec.backtest_metadata.as_ref().unwrap_or(&Value::Null);
    let (prop_evaluation, prop_monte_carlo) = super::prop::backtest(input, request)?;
    let mut fields = json!({"runId":input.spec.run_id,"batchId":metadata["batchId"],"workflow":{"workflowId":request["workflowId"],"workflowVersion":request["workflowVersion"],"name":input.spec.workflow["name"],"specHash":metadata["specHash"],
            "auditProvenance":input.spec.workflow["metadata"]["auditProvenance"]},
        "window":decorate(&window,json!({"timezone":if input.spec.crypto_market.is_some() { "UTC" } else { MARKET_ZONE }})),"universe":{"symbols":request["symbols"],"timeframe":request["timeframe"],"timeframes":request["timeframes"]},
        "execution":execution,"signals":{"count":signal_count,"entryCount":entries,"exitCount":exits,"reverseCount":0,"unclassifiedCount":unclassified,
          "evaluatedBars":native.bars,"firstSignalTime":first.map(utc_clock),"lastSignalTime":last.map(utc_clock),"entryRows":entry_rows},
        "orders":{"total":count*2,"filled":count*2,"rejected":0},"trades":summary,"exitEngine":{"variantId":metadata["eeVariantId"],"triggerCounts":data.trigger_counts,
          "exitStats":data.exit_stats,"entrySessionStats":data.session_stats,"entrySessionDefinition":
              if input.spec.crypto_market.is_some() { json!({"timezone":"UTC","session":"CRYPTO_24X7","rth":null,"eth":null}) }
              else { json!({"timezone":MARKET_ZONE,"rth":"weekdays 09:30-16:00","eth":"all entry times outside RTH"}) }},
        "request":request,"tradeList":trades.iter().map(|t|&t.row).collect::<Vec<_>>(),"logs":[],"notes":[],"runtimeParityShadow":null,
        "taskTemplate":{"templateId":request["taskTemplateId"],"templateVersion":request["taskTemplateVersion"],"templateHash":request["taskTemplateHash"],"feeProfileId":request["execution"]["feeProfileId"]},
        "propFirmEvaluation":prop_evaluation,"propFirmMonteCarlo":prop_monte_carlo});
    super::append_historical_model_fields(&mut fields, metadata);
    let equity_key = if data.research_session { "sessionEquityContract" } else { "dataDayEquityContract" };
    fields[equity_key] = data.day_contract.clone();
    let Value::Object(fields) = fields else { unreachable!("backtest report fields") };
    Ok(Report {
        fields,
        curves: Curves { equity, buy_and_hold, drawdown, daily_pnl,
            data_day_equity: (!data.research_session).then(||data.days.clone()),
            session_equity: data.research_session.then(||data.days.clone()) },
        chart: Chart { bars: chart, markers },
    })
}

pub(super) fn engineering_performance(native: f64, report: f64) -> Value {
    let peak_rss = std::fs::read_to_string("/proc/self/status")
        .ok()
        .and_then(|status| {
            status.lines().find_map(|line| {
                line.strip_prefix("VmHWM:")?
                    .split_whitespace()
                    .next()?
                    .parse::<f64>()
                    .ok()
            })
        })
        .map(|kib| kib / 1024.0);
    json!({"schemaVersion":"native-replay-performance.v1","measurementScope":"ENGINEERING_OBSERVATIONS_NOT_THROUGHPUT_ACCEPTANCE",
        "preparations":[],"preparationCountersComplete":true,"sharedPreparationObservations":0,"referenceRowsRead":null,"historyRowsRead":null,
        "sourcePageCacheHits":null,"sourcePageCacheMisses":null,"sourcePageUnknownObservations":null,"sourceScannedRows":null,"sourceDecodedRows":null,
        "sourceOwnerPageSeconds":null,"coldPreparationSeconds":null,"hotPreparationSeconds":null,"mixedCachePreparationSeconds":null,
        "preparationTimingScope":"SHARED_PREPARATION_TASK_BY_QUERY_OWNER_PAGE_CACHE_NOT_OS_DISK_CACHE_OR_NATIVE_ADMISSION",
        "crossRunAggregationRule":"DEDUPE_PREPARATION_IDENTITY_HASH_BEFORE_SUMMING_SHARED_READS","computation":trace::computation(),"duplicateReads":null,
        "phases":{"nativeReplay":{"calls":1,"seconds":native,"rows":0},"reportGeneration":{"calls":1,"seconds":report,"rows":0}},"nodes":{},
        "windows":null,"windowMeasurementsComplete":true,"timingAggregation":"WORKFLOW_PHASE_AND_SIGNAL_PREPARATION_INCLUDE_CHILD_NODE_TIMES",
        "supportMatrix":null,"peakRssMiB":peak_rss,"rssScope":"WHOLE_PROCESS_HIGH_WATER_NOT_PER_RUN","capacity":null,"performanceComparison":"DEFERRED_TO_TEST_STAGE"})
}
