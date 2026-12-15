use std::collections::BTreeMap;

use serde_json::{Value, json};

use super::{DayEquity, ReportInput, ReportReplay, Trade, decorate, observed_data_days};
use crate::{
    Result, invalid,
    recorded::Side,
};

pub(super) const DAY_BASIS: &str = "OBSERVED_PRIMARY_BAR_LOCAL_DATES";
pub(super) const DAY_VERSION: &str = "native-data-day-equity.v1";
pub(super) const MARKET_ZONE: &str = "America/New_York";

pub(super) struct Data {
    pub days: Vec<Value>,
    pub day_contract: Value,
    pub research_session: bool,
    pub civil_day_pnl: Vec<Value>,
    pub ending: f64,
    pub annualized: Option<f64>,
    pub annualized_reason: Option<&'static str>,
    pub returns: Vec<f64>,
    pub net_sum: f64,
    pub gross: f64,
    pub fees: f64,
    pub wins: Vec<f64>,
    pub losses: Vec<f64>,
    pub closed_drawdown: f64,
    pub exit_reasons: BTreeMap<String, usize>,
    pub trigger_counts: BTreeMap<String, usize>,
    pub exit_stats: Vec<Value>,
    pub session_stats: Vec<Value>,
}

impl Data {
    pub fn new(input: &ReportInput, trades: &[Trade<'_>], simulation: bool) -> Result<Self> {
        let execution = &input.facts.execution;
        let mut ordinary = observed_data_days(&execution.days, input.spec.initial_cash, execution.data_day_bars)?;
        if input.spec.crypto_market.is_some() {
            ordinary.contract["timezone"] = json!("UTC");
            ordinary.contract["observationBasis"] = json!("OBSERVED_PRIMARY_BAR_UTC_DATES");
        }
        let research = match &input.replay {
            ReportReplay::SingleClock(report) => report.research_equity.as_ref(),
            _=>None,
        };
        let research_session=research.is_some();
        let civil_day_pnl = if research_session {
            ordinary.rows.iter().map(|row|json!({"date":row["date"],"pnl":row["pnl"]})).collect()
        } else { Vec::new() };
        let DayEquity { rows:days, contract:day_contract, ending:equity, returns } = match research {
            Some(record) => DayEquity {rows:record.rows.clone(),contract:record.contract.clone(),
                ending:record.ending,returns:record.returns.clone()},
            None=>ordinary,
        };
        let mut ending = input.spec.initial_cash;
        let mut peak = input.spec.initial_cash;
        let (mut net_sum, mut gross, mut fees) = (0.0, 0.0, 0.0);
        let mut closed_drawdown: f64 = 0.0;
        let mut exit_reasons = BTreeMap::new();
        let mut trigger_counts = BTreeMap::new();
        let mut exit_buckets = BTreeMap::<_, Bucket>::new();
        let mut sessions = [Bucket::default(), Bucket::default()];
        for trade in trades {
            net_sum += trade.exit.net;
            gross += trade.exit.gross;
            fees += trade.exit.fee;
            ending += trade.exit.net;
            peak = peak.max(ending);
            closed_drawdown = closed_drawdown.max(peak - ending);
            let reason = trade.exit.reason.as_str();
            *exit_reasons.entry(reason.to_owned()).or_insert(0) += 1;
            let rule = trade.row["eeRuleId"].as_str();
            if let Some(rule) = rule {
                *trigger_counts.entry(rule.to_owned()).or_insert(0) += 1;
            }
            let method = if input.spec.model_report.is_some() { reason } else { rule.unwrap_or(reason) };
            exit_buckets.entry(method.to_owned()).or_default().trade(trade);
            sessions[usize::from(!trade.fill.regular_hours)].trade(trade);
        }
        if let ReportReplay::SingleClock(report) = &input.replay && let Some(accounting) = &report.source_accounting {
            let prepaid = accounting["openEntryCommission"].as_f64().ok_or_else(||invalid("missing source prepaid fee"))?;
            let cash = accounting["cash"].as_f64().ok_or_else(||invalid("missing source cash"))?;
            let marked = accounting["equity"].as_f64().ok_or_else(||invalid("missing source equity"))?;
            if (cash - (ending - prepaid)).abs() > 1e-8 || (marked - equity).abs() > 1e-8 {
                return Err(invalid("source_execution_report_accounting_cash_mismatch"));
            }
            if !simulation { fees += prepaid; }
            ending = marked;
        } else if let ReportReplay::SingleClock(report) = &input.replay
            && input.spec.crypto_market.is_some() && !report.open_entries.is_empty() {
            ending = equity;
        } else if ending != equity && !(matches!(&input.replay,
            ReportReplay::SingleClock(report) if !report.open_entries.is_empty()) && !research_session) {
            return Err(invalid(
                "settled cash does not reconcile with last data day",
            ));
        }
        let (annualized, annualized_reason) = annualized_growth_with_year(input.spec.initial_cash, ending, days.len(), input.spec.annual_days());
        Ok(Self {
            days,
            day_contract,
            research_session,
            civil_day_pnl,
            ending,
            annualized,
            annualized_reason,
            returns,
            closed_drawdown,
            exit_reasons,
            trigger_counts,
            net_sum,
            gross,
            fees,
            wins: trades
                .iter()
                .map(|t| t.exit.net)
                .filter(|&pnl| pnl > 0.0)
                .collect(),
            losses: trades
                .iter()
                .map(|t| t.exit.net)
                .filter(|&pnl| pnl <= 0.0)
                .collect(),
            exit_stats: exit_buckets
                .iter()
                .map(|(method, bucket)| decorate(&bucket.report(), json!({"exitMethod":method})))
                .collect(),
            session_stats: ["RTH", "ETH"]
                .iter()
                .zip(sessions.iter())
                .map(|(name, bucket)| decorate(&bucket.report(), json!({"session":name})))
                .collect(),
        })
    }
}

#[derive(Default)]
struct Stats {
    count: usize,
    pnl: f64,
}

impl Stats {
    fn add(&mut self, pnl: f64) {
        self.count += 1;
        self.pnl += pnl;
    }

    fn report(&self) -> Value {
        let pnl = round(self.pnl, 6);
        json!({"count":self.count,"totalPnl":pnl,"averagePnl":round(mean(pnl,self.count),6)})
    }
}

#[derive(Default)]
pub(in crate::recorded) struct Bucket {
    all: Stats,
    buy: Stats,
    sell: Stats,
}

impl Bucket {
    fn trade(&mut self, trade: &Trade<'_>) {
        self.add(trade.fill.side, trade.exit.net);
    }

    pub(in crate::recorded) fn add(&mut self, side: Side, pnl: f64) {
        self.all.add(pnl);
        let side = match side {
            Side::Long => &mut self.buy,
            Side::Short => &mut self.sell,
        };
        side.add(pnl);
    }

    pub(in crate::recorded) fn report(&self) -> Value {
        decorate(
            &self.all.report(),
            json!({"sideStats":{"buy":self.buy.report(),"sell":self.sell.report()}}),
        )
    }
}

pub(in crate::recorded) fn annualized_growth(initial: f64, ending: f64, days: usize) -> (Option<f64>, Option<&'static str>) {
    annualized_growth_with_year(initial, ending, days, 252.0)
}

pub(in crate::recorded) fn annualized_growth_with_year(initial: f64, ending: f64, days: usize, year: f64) -> (Option<f64>, Option<&'static str>) {
    if days == 0 { return (Some(0.0), None); }
    if ending <= 0.0 { return (Some((ending - initial) / initial), None); }
    let ratio = ending / initial;
    let growth = if ratio.is_finite() && ratio > 0.0 { ratio.ln() } else { ending.ln() - initial.ln() };
    let value = (growth * (year / days as f64)).exp_m1();
    if value.is_finite() { (Some(value), None) } else { (None, Some("ANNUALIZED_RETURN_NOT_REPRESENTABLE")) }
}

pub(in crate::recorded) fn mean(sum: f64, count: usize) -> f64 {
    if count == 0 { 0.0 } else { sum / count as f64 }
}

pub(in crate::recorded) fn round(value: f64, places: usize) -> f64 {
    // Decimal-place rounding, including binary values next to a halfway tie.
    format!("{value:.places$}")
        .parse()
        .expect("finite rounded metric")
}

pub(in crate::recorded) fn moments(returns: &[f64]) -> (f64, f64) {
    let avg = mean(returns.iter().sum(), returns.len());
    let variance = if returns.len() < 2 {
        0.0
    } else {
        returns
            .iter()
            .map(|value| (value - avg).powf(2.0))
            .sum::<f64>()
            / (returns.len() - 1) as f64
    };
    (avg, variance.sqrt())
}

pub(super) fn trade_metrics(
    input: &ReportInput,
    trades: &[Trade<'_>],
    data: &Data,
    window_days: f64,
) -> Value {
    let count = trades.len();
    let gain: f64 = data.wins.iter().sum();
    let loss: f64 = data.losses.iter().sum::<f64>().abs();
    let mut by_close_day = BTreeMap::<_, f64>::new();
    let mut holding_seconds = 0.0;
    let mut holding_bars = 0.0;
    let mut zero_holdings = 0;
    for trade in trades {
        *by_close_day.entry(trade.exit.local_day).or_default() += trade.exit.net;
        holding_seconds += (trade.exit.time - trade.fill.time) as f64;
        let recorded_holding_bars = if matches!(&input.replay, ReportReplay::SingleClock(report) if report.source_accounting.is_some()) {
            trade.row["holdingBars"].as_u64().unwrap_or(0)
        } else {
            trade.exit.holding_bars as u64
        };
        holding_bars += recorded_holding_bars as f64;
        zero_holdings += usize::from(recorded_holding_bars == 0);
    }
    let returns: Vec<_> = by_close_day.values().map(|pnl| pnl / input.spec.initial_cash).collect();
    let (avg, dev) = moments(&returns);
    let sharpe = if dev > 1e-12 {
        avg / dev * input.spec.annual_days().sqrt()
    } else {
        0.0
    };
    let avg_pnl = round(mean(data.net_sum, count), 6);
    let daily = count as f64 / window_days;
    let mut output = json!({"status":if count>0 {"completed"} else {"no_closed_trades"},"source":"simulation_trade_ledger","pricingModel":"bar_close_exit_ledger",
        "closedTrades":count,"totalPnl":round(data.net_sum,6),"grossPnl":round(data.gross,6),"commission":round(data.fees,6),
        "winRate":round(mean(data.wins.len() as f64,count),6),"sharpeRatio":round(sharpe,6),"profitFactor":(loss>0.0).then(||round(gain/loss,6)),
        "expectancy":avg_pnl,"avgPnl":avg_pnl,"maxDrawdown":round(data.closed_drawdown,6),"maxDrawdownPct":input.facts.execution.max_drawdown_pct,
        "tradesPerDay":round(daily,6),"tradesPerYear":round(daily*input.spec.annual_days(),6),"avgHoldingBars":round(mean(holding_bars,count),6),
        "avgHoldingSeconds":round(mean(holding_seconds,count),6),"zeroHoldingTrades":zero_holdings,
        "exitReasonCounts":data.exit_reasons,"exitReasonStats":data.exit_stats,"drawdownBasis":"SHARED_REPLAY_INTRADAY_EQUITY_PEAK_FRACTION"});
    if count > 0 {
        let opposite = *data.exit_reasons.get("opposite_signal").unwrap_or(&0);
        let window = *data.exit_reasons.get("end_of_window").unwrap_or(&0);
        output = decorate(
            &output,
            json!({"eeExitTrades":count-opposite-window,"oppositeSignalExitTrades":opposite,"endWindowExitTrades":window}),
        );
    }
    output
}
