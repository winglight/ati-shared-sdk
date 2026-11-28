use std::io::Write;

use serde::Serialize;

use crate::{
    Result, invalid, json_line,
    plan::{FillModel, Manifest, POINT_VALUE, Plan, Task},
    source::Bar,
};

const STOP_LOSS: &str = "stop_loss";
const HOLDING_LIMIT: &str = "time_stop_max_holding";
const FLATTEN: &str = "flatten_at_end";

#[derive(Clone, Copy)]
struct Position {
    entry_time: i64,
    entry_price: f64,
    holding_bars: u32,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Trade {
    side: &'static str,
    quantity: u32,
    entry_time: i64,
    exit_time: i64,
    entry_price: f64,
    exit_price: f64,
    pnl: f64,
    commission: f64,
    gross_pnl: f64,
    exit_reason: &'static str,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Report {
    input_digest: String,
    mode: Task,
    processed_bars: usize,
    ending_cash: f64,
    max_drawdown_pct: f64,
    trades: Vec<Trade>,
}

pub struct Replay<'a, W> {
    plan: &'a Plan,
    events: &'a mut W,
    position: Option<Position>,
    pending_entry: bool,
    pending_exit: bool,
    cash: f64,
    peak: f64,
    max_drawdown_pct: f64,
    processed_bars: usize,
    trades: Vec<Trade>,
}

impl<'a, W: Write> Replay<'a, W> {
    pub fn new(plan: &'a Plan, events: &'a mut W) -> Self {
        Self {
            plan,
            events,
            position: None,
            pending_entry: false,
            pending_exit: false,
            cash: plan.initial_cash,
            peak: plan.initial_cash,
            max_drawdown_pct: 0.0,
            processed_bars: 0,
            trades: Vec::new(),
        }
    }

    pub fn step(&mut self, bar: Bar, bar_seconds: i64) -> Result<()> {
        let close_time = bar.time + bar_seconds;
        if std::mem::take(&mut self.pending_exit) {
            self.exit(bar.open, bar.time, HOLDING_LIMIT)?;
        }
        if std::mem::take(&mut self.pending_entry) {
            self.enter(bar.open, bar.time)?;
        }

        let body = bar.close - bar.open;
        let triggered = body > self.plan.threshold;
        if triggered {
            json_line(self.events, ("SIGNAL", bar.time, "BUY"))?;
        }
        // Admission sees the position at the time the completed signal batch
        // is observed. A later protective exit cannot reopen this decision.
        let can_enter = triggered && self.position.is_none();
        if let Some(position) = self.position.as_mut() {
            let stop = position.entry_price - self.plan.stop_points;
            if bar.low <= stop {
                let executable_price = bar.open.min(stop).clamp(bar.low, bar.high);
                self.exit(executable_price, close_time, STOP_LOSS)?;
            } else {
                position.holding_bars += 1;
                if position.holding_bars >= self.plan.max_holding_bars {
                    json_line(
                        self.events,
                        (
                            "EE_DECISION",
                            close_time,
                            "EXIT_POSITION",
                            &self.plan.holding_rule_id,
                        ),
                    )?;
                    match self.plan.fill {
                        FillModel::NextBarOpen => self.pending_exit = true,
                        FillModel::BarClose => self.exit(bar.close, close_time, HOLDING_LIMIT)?,
                    }
                } else {
                    json_line(
                        self.events,
                        ("EE_DECISION", close_time, "NO_ACTION", None::<&str>),
                    )?;
                }
            }
        }
        if can_enter {
            json_line(
                self.events,
                ("OPPORTUNITY", close_time, false, false, false, true),
            )?;
            // This prototype accepts only the explicit empty Risk rule set.
            json_line(self.events, ("RISK", bar.time, true))?;
            json_line(
                self.events,
                ("ORDER", bar.time, self.plan.quantity, None::<&str>),
            )?;
            match self.plan.fill {
                FillModel::NextBarOpen => self.pending_entry = true,
                FillModel::BarClose => self.enter(bar.close, close_time)?,
            }
        }
        let equity = self.position.map_or(self.cash, |position| {
            self.cash
                + (bar.close - position.entry_price) * (f64::from(self.plan.quantity) * POINT_VALUE)
        });
        self.observe_equity(equity)?;
        json_line(
            self.events,
            (
                "BAR",
                bar.time,
                self.cash,
                equity,
                self.pending_entry,
                self.position.map(|position| position.entry_price),
                body,
            ),
        )?;
        self.processed_bars += 1;
        Ok(())
    }

    fn enter(&mut self, raw_price: f64, time: i64) -> Result<()> {
        let entry_price = raw_price + self.plan.slippage;
        if self.position.is_some()
            || !entry_price.is_finite()
            || entry_price <= self.plan.stop_points
        {
            return Err(invalid(
                "entry or fixed stop outside prototype price domain",
            ));
        }
        self.position = Some(Position {
            entry_time: time,
            entry_price,
            holding_bars: 0,
        });
        json_line(self.events, ("FILL", time, self.plan.quantity, entry_price))?;
        json_line(self.events, ("ORDER_TERMINAL", time, "FILLED", true))?;
        Ok(())
    }

    fn exit(&mut self, raw_price: f64, time: i64, reason: &'static str) -> Result<()> {
        let position = self
            .position
            .take()
            .ok_or_else(|| invalid("exit without position"))?;
        if time <= position.entry_time {
            return Err(invalid(
                "Historical position exit must be later than its entry.",
            ));
        }
        let exit_price = raw_price - self.plan.slippage;
        let quantity = f64::from(self.plan.quantity);
        let gross_pnl = (exit_price - position.entry_price) * quantity * POINT_VALUE;
        let per_side = quantity * self.plan.fee_per_contract * self.plan.fee_multiplier;
        let commission = per_side + per_side;
        let pnl = gross_pnl - commission;
        self.cash += pnl;
        if exit_price <= 0.0 || !self.cash.is_finite() {
            return Err(invalid("exit outside prototype price or balance domain"));
        }
        let kind = if reason == FLATTEN { "EXIT" } else { "EE" };
        json_line(
            self.events,
            (kind, time, reason, self.plan.quantity, exit_price, pnl),
        )?;
        self.trades.push(Trade {
            side: "LONG",
            quantity: self.plan.quantity,
            entry_time: position.entry_time,
            exit_time: time,
            entry_price: position.entry_price,
            exit_price,
            pnl,
            commission,
            gross_pnl,
            exit_reason: reason,
        });
        Ok(())
    }

    fn observe_equity(&mut self, equity: f64) -> Result<()> {
        if !equity.is_finite() {
            return Err(invalid("non-finite equity"));
        }
        self.peak = self.peak.max(equity);
        self.max_drawdown_pct = self.max_drawdown_pct.max((self.peak - equity) / self.peak);
        Ok(())
    }

    pub fn finish(
        mut self,
        last_bar: Bar,
        manifest: &Manifest,
        mode: Task,
        input_digest: String,
    ) -> Result<Report> {
        if self.processed_bars != manifest.row_count
            || last_bar.time.checked_add(manifest.bar_seconds) != Some(manifest.end_exclusive)
        {
            return Err(invalid("replay window did not finish"));
        }
        // For the supported next-observed-open contract, the replay boundary
        // settles any remaining position at the last completed close.
        if self.position.is_some() {
            self.exit(last_bar.close, manifest.end_exclusive, FLATTEN)?;
            self.observe_equity(self.cash)?;
        }
        Ok(Report {
            input_digest,
            mode,
            processed_bars: self.processed_bars,
            ending_cash: self.cash,
            max_drawdown_pct: self.max_drawdown_pct,
            trades: self.trades,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    fn plan(fill: FillModel) -> Plan {
        Plan {
            threshold: 0.5,
            stop_points: 2.0,
            max_holding_bars: 2,
            holding_rule_id: "holding".into(),
            initial_cash: 100_000.0,
            quantity: 1,
            fee_per_contract: 0.625,
            fee_multiplier: 1.0,
            slippage: 0.25,
            fill,
        }
    }

    #[test]
    fn protection_precedes_entry_when_a_position_was_held_at_decision() {
        let mut stream = Vec::new();
        let plan = plan(FillModel::NextBarOpen);
        let mut state = Replay::new(&plan, &mut stream);
        state
            .step(
                Bar {
                    time: 0,
                    open: 100.0,
                    high: 101.0,
                    low: 99.75,
                    close: 101.0,
                },
                300,
            )
            .unwrap();
        state
            .step(
                Bar {
                    time: 300,
                    open: 100.0,
                    high: 101.0,
                    low: 98.0,
                    close: 101.0,
                },
                300,
            )
            .unwrap();
        assert!(state.position.is_none() && !state.pending_entry);
        assert_eq!(state.trades[0].exit_reason, STOP_LOSS);
        assert_eq!(state.trades[0].exit_price, 98.0);
        assert_eq!(state.cash, 100_000.0 - 5.75);
        let events: Vec<Value> = std::str::from_utf8(&stream)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(events.iter().filter(|event| event[0] == "ORDER").count(), 1);
        assert_eq!(
            events.iter().filter(|event| event[0] == "SIGNAL").count(),
            2
        );
    }

    #[test]
    fn same_close_terminal_settlement_fails_without_changing_the_ledger() {
        let mut stream = Vec::new();
        let plan = plan(FillModel::BarClose);
        let mut state = Replay::new(&plan, &mut stream);
        state
            .step(
                Bar {
                    time: 0,
                    open: 100.0,
                    high: 101.0,
                    low: 99.75,
                    close: 101.0,
                },
                300,
            )
            .unwrap();
        let error = state.exit(101.0, 300, FLATTEN).unwrap_err();
        assert_eq!(
            error.to_string(),
            "Historical position exit must be later than its entry."
        );
        assert!(state.trades.is_empty());
        assert_eq!(state.cash, 100_000.0);
    }
}
