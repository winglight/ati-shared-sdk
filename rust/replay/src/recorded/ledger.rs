//! Single-position MNQM5 ledger for the pinned BBE75 historical requests.

use std::{collections::BTreeMap, io::Write};

use super::{ExitPlan, ReportSpec};

use serde::Serialize;

use super::{
    Bar, Side,
    account::{self, Account, AccountReceipt, Clock, Step},
};
use crate::{
    Result, invalid, json_line,
    plan::{POINT_VALUE, TICK_SIZE},
};

pub(super) const FEE_PER_SIDE: f64 = 0.61;

impl Side {
    pub(super) fn direction(self) -> f64 {
        match self {
            Self::Long => 1.0,
            Self::Short => -1.0,
        }
    }

    pub(super) fn position(self) -> &'static str {
        match self {
            Self::Long => "LONG",
            Self::Short => "SHORT",
        }
    }

    pub(super) fn action(self) -> &'static str {
        if self == Self::Long { "BUY" } else { "SELL" }
    }
}

pub(super) struct Position {
    pub(super) side: Side,
    entry_time: i64,
    pub(super) entry_price: f64,
    source: i64,
    pub(super) account_key: String,
    stop: f64,
    target: f64,
    mae: f64,
    mfe: f64,
    holding_bars: usize,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Protection {
    pub(super) raw_price: f64,
    pub(super) theoretical_price: f64,
    pub(super) order_price: f64,
    pub(super) reason: &'static str,
}

impl Position {
    fn account_observation(&self) -> account::PositionObservation<'_> {
        account::PositionObservation {
            point_value: POINT_VALUE,
            side: self.side,
            entry_price: self.entry_price,
            quantity: 1.0,
            source_key: &self.account_key,
        }
    }

    fn protective_fill(&self, bar: Bar) -> Option<Protection> {
        let is_short = self.side == Side::Short;
        if let Some(stop) = stop_fill(bar, self.side, self.stop) {
            return Some(stop);
        }
        let target = on_grid(self.target, !is_short);
        if if is_short {
            bar.low <= target
        } else {
            bar.high >= target
        } {
            let raw = if is_short {
                target.min(bar.open)
            } else {
                target.max(bar.open)
            };
            return Some(Protection {
                raw_price: raw.clamp(bar.low, bar.high),
                theoretical_price: self.target,
                order_price: target,
                reason: "take_profit",
            });
        }
        None
    }

    fn mark(&self, cash: f64, price: f64) -> f64 {
        cash + (price - self.entry_price) * (POINT_VALUE * self.side.direction())
    }

    fn adverse_mark(&self, cash: f64, bar: Bar) -> f64 {
        self.mark(
            cash,
            if self.side == Side::Long {
                bar.low
            } else {
                bar.high
            },
        )
    }
}

pub(super) fn stop_fill(bar: Bar, side: Side, theoretical_price: f64) -> Option<Protection> {
    protective_fill(bar, side, theoretical_price, TICK_SIZE, false)
}

pub(super) fn protective_fill(bar: Bar, side: Side, theoretical_price: f64, tick: f64, target: bool) -> Option<Protection> {
    let short = side == Side::Short;
    let higher = short != target;
    let level = quantize(theoretical_price, tick, higher);
    let touched = if higher { bar.high >= level } else { bar.low <= level };
    if !touched {
        return None;
    }
    let raw = if higher { level.max(bar.open) } else { level.min(bar.open) };
    Some(Protection {
        raw_price: raw.clamp(bar.low, bar.high),
        theoretical_price,
        order_price: level,
        reason: if target {"take_profit"} else {"stop_loss"},
    })
}

pub(super) fn on_grid(price: f64, up: bool) -> f64 {
    quantize(price, TICK_SIZE, up)
}

pub(super) fn quantize(price: f64, tick: f64, up: bool) -> f64 {
    let ticks = price / tick;
    let exact = ticks.round();
    let ticks = if (ticks-exact).abs() <= 1e-9 { exact } else { ticks };
    let units = if up { ticks.ceil() } else { ticks.floor() };
    if tick == 0.01 { units / 100.0 } else { units * tick }
}

pub(super) struct Ledger<'a, W> {
    out: &'a mut W,
    pending: Option<(i64, Side, f64, String)>,
    position: Option<Position>,
    cash: f64,
    account: Option<Account>,
    execution: ReportExecution,
    total: Option<usize>,
    stride: Option<usize>,
    report_points: usize,
    slippage: f64,
    exit_plan: ExitPlan,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Entry {
    pub(super) time: i64,
    pub(super) source: i64,
    pub(super) source_occurrence: usize,
    pub(super) index: usize,
    pub(super) raw_price: f64,
    pub(super) price: f64,
    #[serde(skip)]
    pub(super) quantity: f64,
    pub(super) side: Side,
    pub(super) initial_stop: Option<f64>,
    pub(super) regular_hours: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Exit {
    pub(super) time: i64,
    pub(super) local_day: i64,
    #[serde(skip)]
    pub(super) settlement_day: i64,
    pub(super) entry_time: i64,
    #[serde(skip)]
    pub(super) entry_source: (i64, usize),
    pub(super) raw_price: f64,
    pub(super) price: f64,
    pub(super) reason: String,
    pub(super) gross: f64,
    pub(super) fee: f64,
    pub(super) net: f64,
    pub(super) cash: f64,
    pub(super) mae: f64,
    pub(super) mfe: f64,
    pub(super) holding_bars: usize,
    pub(super) protection: Option<Protection>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct ReportExecution {
    #[serde(skip)]
    last_equity: (i64, f64, f64),
    pub(super) bars: usize,
    #[serde(skip)]
    pub(super) data_day_bars: usize,
    pub(super) last_bar: i64,
    pub(super) peak: f64,
    pub(super) max_drawdown: f64,
    pub(super) max_drawdown_pct: f64,
    pub(super) days: BTreeMap<i64, (usize, f64)>,
    pub(super) extrema: Vec<(i64, f64, f64)>,
    pub(super) signals: BTreeMap<i64, usize>,
    pub(super) entries: Vec<Entry>,
    pub(super) exits: Vec<Exit>,
}

impl ReportExecution {
    pub(super) fn new(initial_cash: f64) -> Self {
        Self {
            bars: 0,
            data_day_bars: 0,
            last_bar: 0,
            last_equity: (0, initial_cash, 0.0),
            peak: initial_cash,
            max_drawdown: 0.0,
            max_drawdown_pct: 0.0,
            days: BTreeMap::new(),
            extrema: Vec::new(),
            signals: BTreeMap::new(),
            entries: Vec::new(),
            exits: Vec::new(),
        }
    }

    fn update_equity(&mut self, equity: f64) -> f64 {
        self.peak = self.peak.max(equity);
        let drawdown = self.peak - equity;
        self.max_drawdown = self.max_drawdown.max(drawdown);
        self.max_drawdown_pct = self.max_drawdown_pct.max(drawdown / self.peak);
        drawdown
    }

    pub(super) fn observe(&mut self, bar: Bar, equity: f64, total: Option<usize>, stride: Option<usize>) {
        self.observe_with_day(bar, Some(account::market_day(bar)), equity, total, stride);
    }

    pub(super) fn observe_with_day(&mut self, bar: Bar, day: Option<i64>, equity: f64, total: Option<usize>, stride: Option<usize>) {
        if let Some(day) = day {
            let daily = self.days.entry(day).or_default();
            daily.0 += 1;
            daily.1 = equity;
            self.data_day_bars += 1;
        }
        let drawdown = self.update_equity(equity);
        let time = bar.start;
        self.last_equity = (time, equity, drawdown);
        if stride.is_none_or(|stride| self.bars % stride == 0) || total == Some(self.bars + 1) {
            self.extrema.push(self.last_equity);
        }
        self.last_bar = time;
        self.bars += 1;
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct ReportFacts {
    pub(super) schema: &'static str,
    pub(super) execution: ReportExecution,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) account: Option<AccountReceipt>,
}

impl<'a, W: Write> Ledger<'a, W> {
    pub fn new(
        out: &'a mut W, total: Option<usize>, stride: Option<usize>, report_points: usize,
        spec: &ReportSpec, exit_plan: ExitPlan,
    ) -> Self {
        let initial_cash = spec.initial_cash;
        Self {
            out,
            pending: None,
            position: None,
            cash: initial_cash,
            account: spec.record_account.then(|| Account::new(initial_cash)),
            execution: ReportExecution::new(initial_cash),
            total,
            stride,
            report_points,
            slippage: spec.slippage_ticks * TICK_SIZE,
            exit_plan,
        }
    }

    pub fn step(&mut self, bar: Bar, signal: Option<(Side, f64)>) -> Result<bool> {
        let time = bar.start;
        let mut filled = false;
        if let Some((source, side, reference, account_key)) = self.pending.take() {
            let direction = side.direction();
            let price = bar.open + direction * self.slippage;
            let stop = reference - direction * self.exit_plan.reference_offset_ticks * TICK_SIZE;
            let risk = (price - stop) * direction;
            if risk <= 0.0 {
                return Err(invalid("reference stop crossed at observed entry open"));
            }
            self.position = Some(Position {
                side,
                entry_time: time,
                entry_price: price,
                source,
                account_key,
                stop,
                target: price + direction * risk * self.exit_plan.reward_risk,
                mae: 0.0,
                mfe: 0.0,
                holding_bars: 0,
            });
            filled = true;
            self.execution.entries.push(Entry {
                time,
                source,
                source_occurrence: 0,
                side,
                index: self.execution.bars,
                raw_price: bar.open,
                price,
                quantity: 1.0,
                initial_stop: Some(stop),
                regular_hours: account::regular_hours(bar),
            });
            if let Some((account, position)) = self.account.as_mut().zip(self.position.as_ref()) {
                account.event(Step::Fill { time, day: time.div_euclid(86400), timezone: "UTC".into(),
                    source_key: position.account_key.clone() });
            }
            json_line(self.out, ("FILL", time, price))?;
            json_line(self.out, ("ORDER_TERMINAL", time, "FILLED", true))?;
            if source >= time {
                return Err(invalid("recorded next-open order clock is not causal"));
            }
        }
        let was_flat = self.position.is_none();
        let protection = self
            .position
            .as_ref()
            .and_then(|position| position.protective_fill(bar));
        let clock = self.account.as_ref().map(|_| Clock::new(bar));
        if let Some((account, clock)) = self.account.as_mut().zip(clock.as_ref()) {
            let pre_equity = self.position.as_ref().map_or(self.cash, |position| {
                let mark = position.adverse_mark(self.cash, bar);
                match &protection {
                    Some(fill) if fill.reason == "stop_loss" => {
                        mark.max(position.mark(self.cash, fill.raw_price))
                    }
                    _ => mark,
                }
            });
            account.observe(
                clock,
                self.position.as_ref().map(Position::account_observation),
                self.cash,
                pre_equity,
                filled,
                signal.is_some(),
                None,
            )?;
        }
        if let Some((side, _)) = signal {
            self.execution.signals.insert(time, self.execution.bars);
            if let Some((account, position)) = self.account.as_mut().zip(self.position.as_ref()) {
                account.event(Step::Blocked {
                    time,
                    occurrence: 0,
                    blocker: position.account_key.clone(),
                    after_close_fill: false,
                });
            }
            json_line(
                self.out,
                (
                    "SIGNAL",
                    time,
                    if side == Side::Long { "BUY" } else { "SELL" },
                ),
            )?;
        }
        if let Some(position) = self.position.as_mut() {
            let favorable = (bar.close - position.entry_price) * position.side.direction();
            position.mfe = position.mfe.max(favorable);
            position.mae = position.mae.max(-favorable);
            if let Some(protection) = protection {
                let slipped = protection.raw_price - position.side.direction() * self.slippage;
                let exit = if protection.reason == "stop_loss" {
                    slipped
                } else if position.side == Side::Short {
                    slipped.min(protection.order_price)
                } else {
                    slipped.max(protection.order_price)
                };
                self.settle(
                    bar,
                    exit,
                    protection.raw_price,
                    protection.reason,
                    Some(protection),
                )?;
            } else {
                position.holding_bars += 1;
                json_line(self.out, ("EE_DECISION", bar.end, "NO_ACTION"))?;
            }
        }
        if let Some((side, reference)) = signal.filter(|_| was_flat) {
            if let Some(account) = &mut self.account {
                account.event(Step::Admission { time, occurrence: 0, paired: false });
            }
            json_line(
                self.out,
                ("OPPORTUNITY", bar.end, false, false, false, true),
            )?;
            json_line(self.out, ("RISK", time, true))?;
            json_line(self.out, ("ORDER", time, "SUBMITTED", 1))?;
            self.pending = Some((
                time,
                side,
                reference,
                account::source_key(time, side, bar.close, reference),
            ));
        }
        let post_equity = self
            .position
            .as_ref()
            .map_or(self.cash, |position| position.adverse_mark(self.cash, bar));
        if let Some((account, clock)) = self.account.as_mut().zip(clock.as_ref()) {
            account.observe(
                clock,
                self.position.as_ref().map(Position::account_observation),
                self.cash,
                post_equity,
                false,
                false,
                None,
            )?;
        }
        let held = self.position.as_ref().map(|position| {
            (
                position.side.position(),
                1,
                position.entry_price,
                position.entry_time,
                position.stop,
                position.target,
            )
        });
        let equity = self.position.as_ref().map_or(self.cash, |position| {
            self.cash
                + (bar.close - position.entry_price) * (POINT_VALUE * position.side.direction())
        });
        self.execution.observe(bar, equity, self.total, self.stride);
        json_line(
            self.out,
            ("BAR", time, self.cash, equity, held, self.pending.is_some()),
        )?;
        Ok(filled)
    }

    fn settle(
        &mut self,
        bar: Bar,
        price: f64,
        raw_price: f64,
        reason: &'static str,
        protection: Option<Protection>,
    ) -> Result<()> {
        let time = bar.end;
        let position = self
            .position
            .take()
            .ok_or_else(|| invalid("settlement has no held lot"))?;
        if time <= position.entry_time {
            return Err(invalid("settlement is not later than entry"));
        }
        let gross = (price - position.entry_price) * position.side.direction() * POINT_VALUE;
        let fee = FEE_PER_SIDE + FEE_PER_SIDE;
        let net = gross - fee;
        self.cash += net;
        self.execution.exits.push(Exit {
            time,
            local_day: account::market_close_day(bar),
            settlement_day: account::market_time_day(bar, time),
            entry_time: position.entry_time,
            entry_source: (position.source, 0),
            raw_price,
            price,
            reason: reason.to_owned(),
            gross,
            fee,
            net,
            cash: self.cash,
            mae: position.mae,
            mfe: position.mfe,
            holding_bars: position.holding_bars,
            protection,
        });
        if let Some(account) = &mut self.account {
            account.event(Step::Settlement { time });
        }
        let kind = if reason == "flatten_at_end" {
            "EXIT"
        } else {
            "EE"
        };
        json_line(
            self.out,
            (
                kind,
                time,
                reason,
                price,
                gross,
                fee,
                net,
                position.entry_time,
                position.entry_price,
                position.mae,
                position.mfe,
            ),
        )?;
        Ok(())
    }

    pub fn finish(mut self, bar: Bar) -> Result<ReportFacts> {
        if self.execution.extrema.last().is_some_and(|sample| sample.0 != self.execution.last_bar) {
            self.execution.extrema.push(self.execution.last_equity);
        }
        if let Some(position) = &self.position {
            self.settle(
                bar,
                bar.close - position.side.direction() * self.slippage,
                bar.close,
                "flatten_at_end",
                None,
            )?;
            self.execution
                .days
                .get_mut(&account::market_day(bar))
                .expect("observed closing day")
                .1 = self.cash;
            let drawdown = self.execution.update_equity(self.cash);
            *self
                .execution
                .extrema
                .last_mut()
                .expect("observed terminal curve sample") = (bar.start, self.cash, drawdown);
        }
        if self.total.is_some_and(|expected| self.execution.bars != expected) || self.pending.is_some() {
            return Err(invalid("incomplete BBE75 report facts"));
        }
        let total = self.execution.bars;
        if self.stride.is_none() {
            let interval = total.div_ceil(self.report_points);
            let mut index = 0;
            self.execution.extrema.retain(|_| {
                index += 1;
                (index - 1) % interval == 0 || index == total
            });
        }
        Ok(ReportFacts {
            schema: "ati-bbe75-studio-facts.v1",
            execution: self.execution,
            account: self.account.map(|account| account.finish(total)).transpose()?,
        })
    }
}
