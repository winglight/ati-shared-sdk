//! Project Studio observations from the shared-account fills and mark-to-market clock.

use std::collections::BTreeMap;

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

use super::{Market, Plan, backtest_report, simulation_report, super::{CLOSED, CLOSED_PLAIN, CLOSED_SNAKE_CASE, EXPLICIT_END,
    HORIZONS, account::utc_clock, sample_indices,
    single_clock::lifecycle::ascii_json, studio::observed_data_days}};

const TRACE_LIMIT: usize = 10_000;

pub(super) fn account_risk(risk: &Value, events: &[Value]) -> Value {
    let mut result = risk.clone();
    result["transitions"] = json!(events.iter().filter(|row| row["kind"] == "ACCOUNT_RISK").map(|row| {
        let mut facts = row["facts"].clone();
        facts["timestamp"] = json!(utc_clock(row["time"].as_i64().expect("account risk clock")));
        facts["symbol"] = row["symbol"].clone();
        facts
    }).collect::<Vec<_>>());
    result
}

pub(super) struct Capture<'a> {
    run_id: &'a str,
    equity: Vec<Value>,
    drawdown: Vec<Value>,
    dates: BTreeMap<i64, (usize, f64)>,
    max_fraction: f64,
}

impl<'a> Capture<'a> {
    pub(super) fn new(run_id: &'a str) -> Self {
        Self { run_id, equity: Vec::new(), drawdown: Vec::new(), dates: BTreeMap::new(), max_fraction: 0.0 }
    }

    pub(super) fn observe(&mut self, time: i64, day: i64, equity: f64, peak: f64) {
        let time = utc_clock(time);
        let drop = peak - equity;
        let fraction = drop / peak;
        self.max_fraction = self.max_fraction.max(fraction);
        self.equity.push(json!({"time":time, "equity":equity}));
        self.drawdown.push(json!({"time":time, "drawdown":drop, "drawdownPct":fraction}));
        let observations = self.dates.entry(day).or_default();
        observations.0 += 1;
        observations.1 = equity;
    }

    pub(super) fn finish(self, plan: &Plan, markets: &[Market<'_>], ledger: &Value) -> Result<Value> {
        let events = ledger["events"].as_array().expect("captured native event list");
        let data_days = observed_data_days(&self.dates, plan.initial_cash, self.equity.len())?;
        let bars: BTreeMap<_, _> = markets.iter().map(|market| (market.source.symbol.as_str(), &market.bars)).collect();
        let mut forward = Vec::new();
        let trades = ledger["tradeList"].as_array().expect("captured native trade list").iter().enumerate().map(|(index, trade)| {
            let symbol = trade["symbol"].as_str().expect("native trade instrument");
            let opened = trade["entryTime"].as_i64().expect("native trade entry clock");
            let closed = trade["exitTime"].as_i64().expect("native trade exit clock");
            let series = bars.get(symbol).ok_or_else(|| invalid("shared report trade has no market clock"))?;
            let mut trade = trade.clone();
            trade["tradeId"] = json!(format!("{}:shared:{}", self.run_id, index + 1));
            trade["entryTime"] = json!(utc_clock(opened));
            trade["exitTime"] = json!(utc_clock(closed));
            trade["holdingSeconds"] = json!(closed - opened);
            trade["holdingBars"] = json!(series.partition_point(|row| row.end <= closed)
                - series.partition_point(|row| row.end <= opened));
            if let Ok(entry) = series.binary_search_by_key(&opened, |bar| bar.start) {
                let price = trade["entryPrice"].as_f64().expect("filled entry price");
                let direction = if trade["side"] == "SHORT" { -1.0 } else { 1.0 };
                let horizons = HORIZONS.map(|horizon| {
                    let pnl = series.get(entry + horizon).map(|bar| direction * (bar.close - price));
                    json!({"horizonBars":horizon,"pnl":pnl,"pnlPercent":pnl.map(|pnl| pnl / price * 100.0)})
                });
                forward.push(json!({"tradeId":trade["tradeId"],"timestamp":utc_clock(opened).replace("+00:00", "Z"),
                    "side":trade["side"],"entryPrice":price,"holdingSeconds":closed-opened,"horizons":horizons}));
            }
            Ok(trade)
        }).collect::<Result<Vec<_>>>()?;
        let count = bars.values().map(|rows| rows.len()).sum::<usize>();
        let trace = self.trace(events, count)?;
        let symbols: BTreeMap<_, _> = bars.iter().map(|(&symbol, rows)| (symbol, rows.len())).collect();
        let mut projection = json!({"schemaVersion":"shared-account-studio-projection.v1", "tradeList":trades,
            "curves":{"equity":self.equity,"drawdown":self.drawdown,"dataDayEquity":data_days.rows},
            "maxDrawdownPct":self.max_fraction,"dataDayEquityContract":data_days.contract,"executionTrace":trace,
            "marketBarCounts":symbols,"forwardEntryRows":forward});
        if let Some(envelope) = &plan.studio_simulation {
            let (report,stress) = simulation_report::build(envelope, plan, markets, ledger, &projection)?;
            projection["simulationReport"] = report;
            if let Some(stress) = stress {
                projection["simulationStress"] = stress;
            }
        }
        if let Some(points) = plan.studio_chart_points {
            let charts: BTreeMap<_, _> = markets.iter().map(|market| {
                let symbol = market.source.symbol.as_str();
                let timeframe = market.source.timeframe.as_str();
                let rows = sample_indices(market.bars.len(), points).map(|index| {
                    let row = market.bars[index];
                    let stamp = utc_clock(row.start).replace("+00:00", "Z");
                    let mut fields = market.chart_fields.get(&row.start).map(|fields| fields.as_ref().clone())
                        .unwrap_or_else(|| {
                            let mut original = serde_json::Map::new();
                            if row.source_flags & EXPLICIT_END != 0 {
                                original.insert("end".into(), json!(utc_clock(row.end).replace("+00:00", "Z")));
                            }
                            for (flag, key) in [(CLOSED, "isClosed"), (CLOSED_SNAKE_CASE, "is_closed"), (CLOSED_PLAIN, "closed")] {
                                if row.source_flags & flag != 0 { original.insert(key.into(), Value::Bool(true)); }
                            }
                            original
                        });
                    let mut typed = json!({"timestamp":stamp,"time":stamp,"symbol":symbol,"timeframe":timeframe,
                        "open":row.open,"high":row.high,"low":row.low,"close":row.close,"volume":row.volume});
                    fields.append(typed.as_object_mut().expect("chart OHLCV fields"));
                    Value::Object(fields)
                }).collect::<Vec<_>>();
                (symbol, rows)
            }).collect();
            projection["chartBarsBySymbol"] = json!(charts);
            if let Some(envelope) = &plan.studio_backtest {
                return backtest_report::build(envelope, plan, markets, points, ledger, projection, &data_days.returns);
            }
        }
        Ok(projection)
    }

    fn trace(&self, source: &[Value], observed: usize) -> Result<Value> {
        let mut counts = BTreeMap::new();
        let mut events = Vec::with_capacity(source.len().min(TRACE_LIMIT));
        let mut digest = Sha256::new();
        for (index, row) in source.iter().enumerate() {
            let kind = row["kind"].as_str().expect("native trace kind");
            let time = utc_clock(row["time"].as_i64().expect("native trace clock"));
            let mut facts = row["facts"].clone();
            facts["symbol"] = row["symbol"].clone();
            let event = json!({"sequence":index+1,"kind":kind,"runId":self.run_id,"eventTime":time,
                "sourceSignalKey":row["sourceSignalKey"],"facts":facts});
            let encoded = serde_json::to_string(&event)?;
            digest.update(ascii_json(&encoded).as_bytes());
            digest.update(b"\n");
            *counts.entry(kind).or_insert(0) += 1;
            if index < TRACE_LIMIT {
                events.push(event);
            }
        }
        Ok(json!({"schemaVersion":"native-execution-trace.v1", "runId":self.run_id, "observedBars":observed,
            "sourceWindowCompleteness":"OWNED_BY_HISTORICAL_DATA_ADMISSION", "finalChunkObserved":true,
            "coverage":"ACTUAL_SHARED_KERNEL_OBSERVATIONS", "eventCount":source.len(), "counts":counts,
            "computationMetrics":{"basis":"ACTUAL_KERNEL_AND_FORMULA_EVALUATOR_INPUT_ROWS", "numericOperations":"NOT_COUNTED",
                "invocations":{}, "inputRows":{}}, "eventStreamHash":format!("{:x}",digest.finalize()),
            "limit":TRACE_LIMIT, "truncated":source.len() > TRACE_LIMIT, "events":events}))
    }
}
