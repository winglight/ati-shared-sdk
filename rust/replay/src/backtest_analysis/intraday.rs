use std::collections::BTreeMap;

use chrono::{DateTime, FixedOffset};
use serde_json::{Value, json};

use super::{Trade, paths::{ordered, quantile}};

#[derive(Default)]
struct Day {
    pnl: f64,
    loss: f64,
    count: usize,
    streak: usize,
    longest: usize,
    halted: bool,
}

impl Day {
    fn record(&mut self, pnl: f64) {
        self.count += 1;
        self.pnl += pnl;
        if pnl < 0.0 {
            self.loss -= pnl;
            self.streak += 1;
            self.longest = self.longest.max(self.streak);
        } else {
            self.streak = 0;
        }
    }
}

#[derive(Clone, Copy)]
enum Rule {
    DailyLoss(f64),
    ConsecutiveLosses(usize),
    DailyTrades(usize),
}

impl Rule {
    fn replay(self, trades: &[(&Trade, DateTime<FixedOffset>, &str)], original: f64, tail: f64) -> Value {
        let (mut triggers, mut blocked, mut missed, mut allowed) = (0, 0, 0.0, 0.0);
        let mut days = BTreeMap::<&str, Day>::new();
        for &(trade, _, day) in trades {
            let state = days.entry(day).or_default();
            if state.halted {
                blocked += 1;
                missed += trade.pnl;
                continue;
            }
            if let Self::DailyTrades(max) = self && state.count >= max {
                triggers += 1;
                blocked += 1;
                missed += trade.pnl;
                state.halted = true;
                continue;
            }
            state.record(trade.pnl);
            allowed += trade.pnl;
            state.halted = match self {
                Self::DailyLoss(max) => state.pnl <= -max,
                Self::ConsecutiveLosses(max) => state.streak >= max,
                Self::DailyTrades(_) => false,
            };
            triggers += usize::from(state.halted);
        }
        let stressed = days.values().map(|day| day.loss).sum::<f64>();
        let (rule, value, basis, path) = match self {
            Self::DailyLoss(amount) => ("maxDailyLossAmount", json!(amount), "P75 absolute losing-day PnL in America/New_York trading days",
                "runtimeSpecs.riskSpec.rules.account[daily_max_loss].params.maxDailyLoss"),
            Self::ConsecutiveLosses(count) => ("maxConsecutiveLosses", json!(count), "P75 daily max consecutive losing trades",
                "runtimeSpecs.riskSpec.rules.preEntry[loss_streak_gate].params.maxConsecutiveLosses"),
            Self::DailyTrades(count) => ("maxTradesPerDay", json!(count), "P90 daily trade count",
                "runtimeSpecs.riskSpec.rules.preEntry[daily_trade_limit].params.maxTradesPerDay"),
        };
        json!({"rule":rule,"value":value,"basis":basis,"recommendationType":"next_experiment","triggerCount":triggers,
            "blockedTradeCount":blocked,"blockedPnl":money(missed),"pnlImpact":money(allowed-original),
            "tailLossImprovement":money(tail-stressed),"originalTailLoss":money(tail),"stressedTailLoss":money(stressed),
            "patch":{"mode":"manual_review","targetPath":path,"operation":"set","value":value}})
    }
}

fn money(value: f64) -> f64 {
    // Formatting the original binary float preserves Python's decimal rounding at half-cent boundaries.
    format!("{value:.2}").parse().expect("finite settlement amount")
}

pub(super) fn evaluate(trades: &[Trade]) -> crate::Result<Value> {
    let mut rows = Vec::with_capacity(trades.len());
    let mut days = BTreeMap::<&str, Day>::new();
    for trade in trades {
        let Some(clock) = trade.exit_time.as_deref().or(trade.entry_time.as_deref()) else { continue };
        let clock = DateTime::parse_from_rfc3339(clock)?;
        let day = trade.new_york_day.as_deref().ok_or_else(|| crate::invalid("timestamped backtest trade requires its New York day"))?;
        days.entry(day).or_default().record(trade.pnl);
        rows.push((trade, clock, day));
    }
    if days.is_empty() {
        return Ok(json!({"status":"blocked","reason":"No timestamped trades are available for intraday stop rule synthesis."}));
    }
    let original = rows.iter().map(|(trade, _, _)| trade.pnl).sum();
    let tail = days.values().map(|day| day.loss).sum();
    rows.sort_by_key(|(_, clock, _)| *clock);
    let mut losses: Vec<_> = days.values().filter(|day| day.pnl < 0.0).map(|day| -day.pnl).collect();
    let mut streaks: Vec<_> = days.values().map(|day| day.longest as f64).collect();
    let mut counts: Vec<_> = days.values().map(|day| day.count as f64).collect();
    for values in [&mut losses, &mut streaks, &mut counts] { ordered(values); }
    let mut rules = Vec::new();
    if !losses.is_empty() {
        rules.push(Rule::DailyLoss(money(quantile(&losses, 0.75))));
    }
    if streaks.last().is_some_and(|streak| *streak > 0.0) {
        rules.push(Rule::ConsecutiveLosses(quantile(&streaks, 0.75).round_ties_even().max(1.0) as usize));
    }
    rules.push(Rule::DailyTrades(quantile(&counts, 0.9).round_ties_even().max(1.0) as usize));
    let candidates: Vec<_> = rules.into_iter().map(|rule| rule.replay(&rows, original, tail)).collect();
    let summaries: Vec<_> = days.iter().map(|(day, stats)| json!({"day":day,"pnl":money(stats.pnl),"trades":stats.count,
        "maxLossStreak":stats.longest,"tailLoss":money(stats.loss)})).collect();
    Ok(json!({"status":"candidate_generated","timezone":"America/New_York","dayCount":days.len(),"daily":summaries,"candidates":candidates}))
}
