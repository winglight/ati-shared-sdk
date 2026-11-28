use std::collections::BTreeMap;

use serde_json::{Value, json};

use super::{ReportInput, Trade, decorate};
use crate::{
    Result, invalid,
    recorded::{Side, account::date},
};

pub(super) const DAY_BASIS: &str = "OBSERVED_PRIMARY_BAR_LOCAL_DATES";
pub(super) const DAY_VERSION: &str = "native-data-day-equity.v1";
pub(super) const MARKET_ZONE: &str = "America/New_York";

pub(super) struct Data {
    pub days: Vec<Value>,
    pub day_contract: Value,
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
    pub exit_reasons: BTreeMap<&'static str, usize>,
    pub trigger_counts: BTreeMap<&'static str, usize>,
    pub exit_stats: Vec<Value>,
    pub session_stats: Vec<Value>,
}

impl Data {
    pub fn new(input: &ReportInput, trades: &[Trade<'_>]) -> Result<Self> {
        let mut days = Vec::new();
        let mut returns = Vec::new();
        let mut equity = input.spec.initial_cash;
        let mut observed = 0;
        for (&day, &(count, mark)) in &input.facts.execution.days {
            let pnl = mark - equity;
            days.push(json!({"date":date(day),"observedBarCount":count,"equity":mark,"pnl":pnl}));
            if equity > 0.0 {
                returns.push(pnl / equity);
            }
            equity = mark;
            observed += count;
        }
        if observed != input.facts.execution.bars || observed == 0 {
            return Err(invalid("incomplete Studio data-day equity"));
        }
        let day_contract = json!({"schemaVersion":DAY_VERSION,"status":"OBSERVED","observationBasis":DAY_BASIS,"timezone":MARKET_ZONE,
            "sessionCount":days.len(),"observedBarCount":observed,"accountingBasis":"OBSERVED_LAST_BAR_MTM_WITH_TERMINAL_SETTLEMENT"});
        let mut ending = input.spec.initial_cash;
        let mut peak = input.spec.initial_cash;
        let mut closed_drawdown: f64 = 0.0;
        let mut exit_reasons = BTreeMap::new();
        let mut trigger_counts = BTreeMap::new();
        let mut exit_buckets = BTreeMap::<_, Bucket>::new();
        let mut sessions = [Bucket::default(), Bucket::default()];
        for trade in trades {
            ending += trade.exit.net;
            peak = peak.max(ending);
            closed_drawdown = closed_drawdown.max(peak - ending);
            let reason = trade.exit.reason;
            *exit_reasons.entry(reason).or_insert(0) += 1;
            if trade.exit.protection.is_some() {
                *trigger_counts.entry(reason).or_insert(0) += 1;
            }
            exit_buckets.entry(reason).or_default().trade(trade);
            sessions[usize::from(!trade.fill.regular_hours)].trade(trade);
        }
        if ending != equity {
            return Err(invalid(
                "settled cash does not reconcile with last data day",
            ));
        }
        let (annualized, annualized_reason) = if ending > 0.0 {
            let value = ((ending / input.spec.initial_cash).ln() * (252.0 / days.len() as f64)).exp_m1();
            if value.is_finite() {
                (Some(value), None)
            } else {
                (None, Some("ANNUALIZED_RETURN_NOT_REPRESENTABLE"))
            }
        } else {
            (Some((ending - input.spec.initial_cash) / input.spec.initial_cash), None)
        };
        Ok(Self {
            days,
            day_contract,
            ending,
            annualized,
            annualized_reason,
            returns,
            closed_drawdown,
            exit_reasons,
            trigger_counts,
            net_sum: trades.iter().map(|t| t.exit.net).sum(),
            gross: trades.iter().map(|t| t.exit.gross).sum(),
            fees: trades.iter().map(|t| t.exit.fee).sum(),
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
struct Bucket {
    all: Stats,
    buy: Stats,
    sell: Stats,
}

impl Bucket {
    fn trade(&mut self, trade: &Trade<'_>) {
        self.all.add(trade.exit.net);
        let side = match trade.fill.side {
            Side::Long => &mut self.buy,
            Side::Short => &mut self.sell,
        };
        side.add(trade.exit.net);
    }

    fn report(&self) -> Value {
        decorate(
            &self.all.report(),
            json!({"sideStats":{"buy":self.buy.report(),"sell":self.sell.report()}}),
        )
    }
}

pub(super) fn mean(sum: f64, count: usize) -> f64 {
    if count == 0 { 0.0 } else { sum / count as f64 }
}

pub(super) fn round(value: f64, places: usize) -> f64 {
    // Decimal-place rounding, including binary values next to a halfway tie.
    format!("{value:.places$}")
        .parse()
        .expect("finite rounded metric")
}

pub(super) fn moments(returns: &[f64]) -> (f64, f64) {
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
        holding_bars += trade.exit.holding_bars as f64;
        zero_holdings += usize::from(trade.exit.holding_bars == 0);
    }
    let returns: Vec<_> = by_close_day.values().map(|pnl| pnl / input.spec.initial_cash).collect();
    let (avg, dev) = moments(&returns);
    let sharpe = if dev > 1e-12 {
        avg / dev * 252.0_f64.sqrt()
    } else {
        0.0
    };
    let avg_pnl = round(mean(data.net_sum, count), 6);
    let daily = count as f64 / window_days;
    let mut output = json!({"status":if count>0 {"completed"} else {"no_closed_trades"},"source":"simulation_trade_ledger","pricingModel":"bar_close_exit_ledger",
        "closedTrades":count,"totalPnl":round(data.net_sum,6),"grossPnl":round(data.gross,6),"commission":round(data.fees,6),
        "winRate":round(mean(data.wins.len() as f64,count),6),"sharpeRatio":round(sharpe,6),"profitFactor":(loss>0.0).then(||round(gain/loss,6)),
        "expectancy":avg_pnl,"avgPnl":avg_pnl,"maxDrawdown":round(data.closed_drawdown,6),"maxDrawdownPct":input.facts.execution.max_drawdown_pct,
        "tradesPerDay":round(daily,6),"tradesPerYear":round(daily*252.0,6),"avgHoldingBars":round(mean(holding_bars,count),6),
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
