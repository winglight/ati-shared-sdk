//! Single-position MNQM5 ledger for the pinned BBE75 historical requests.

use std::{collections::BTreeMap, io::Write};

use serde::Serialize;

use super::{
    Bar, Side,
    account::{self, Account, AccountReceipt, Clock, Step},
};
use crate::{
    Result, invalid, json_line,
    plan::{POINT_VALUE, TICK_SIZE},
};

const FEE_PER_SIDE: f64 = 0.61;
const INITIAL_CASH: f64 = 100_000.0;

impl Side {
    fn direction(self) -> f64 {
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
    pub(super) account_key: String,
    stop: f64,
    target: f64,
    mae: f64,
    mfe: f64,
    holding_bars: usize,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Protection {
    pub(super) raw_price: f64,
    pub(super) theoretical_price: f64,
    pub(super) order_price: f64,
    pub(super) reason: &'static str,
}

impl Position {
    fn protective_fill(&self, bar: Bar) -> Option<Protection> {
        let is_short = self.side == Side::Short;
        let stop = on_grid(self.stop, is_short);
        let target = on_grid(self.target, !is_short);
        if if is_short {
            bar.high >= stop
        } else {
            bar.low <= stop
        } {
            let raw = if is_short {
                stop.max(bar.open)
            } else {
                stop.min(bar.open)
            };
            return Some(Protection {
                raw_price: raw.clamp(bar.low, bar.high),
                theoretical_price: self.stop,
                order_price: stop,
                reason: "stop_loss",
            });
        }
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

fn on_grid(price: f64, up: bool) -> f64 {
    let ticks = price / TICK_SIZE;
    if up {
        ticks.ceil() * TICK_SIZE
    } else {
        ticks.floor() * TICK_SIZE
    }
}

pub(super) struct Ledger<'a, W> {
    out: &'a mut W,
    pending: Option<(i64, Side, f64, String)>,
    position: Option<Position>,
    cash: f64,
    account: Account,
    execution: ReportExecution,
    total: usize,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Entry {
    pub(super) time: i64,
    pub(super) source: i64,
    pub(super) index: usize,
    pub(super) raw_price: f64,
    pub(super) price: f64,
    pub(super) side: Side,
    pub(super) initial_stop: f64,
    pub(super) regular_hours: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Exit {
    pub(super) time: i64,
    pub(super) local_day: i64,
    pub(super) entry_time: i64,
    pub(super) raw_price: f64,
    pub(super) price: f64,
    pub(super) reason: &'static str,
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
    pub(super) bars: usize,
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
    fn update_equity(&mut self, equity: f64) -> f64 {
        self.peak = self.peak.max(equity);
        let drawdown = self.peak - equity;
        self.max_drawdown = self.max_drawdown.max(drawdown);
        self.max_drawdown_pct = self.max_drawdown_pct.max(drawdown / self.peak);
        drawdown
    }

    fn observe(&mut self, bar: Bar, equity: f64, total: usize) {
        let day = self.days.entry(account::market_day(bar)).or_default();
        day.0 += 1;
        day.1 = equity;
        let drawdown = self.update_equity(equity);
        let time = bar.end - 60;
        if self.bars % total.div_ceil(5000) == 0 || self.bars + 1 == total {
            self.extrema.push((time, equity, drawdown));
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
    pub(super) account: AccountReceipt,
}

impl<'a, W: Write> Ledger<'a, W> {
    pub fn new(out: &'a mut W, total: usize) -> Self {
        Self {
            out,
            pending: None,
            position: None,
            cash: INITIAL_CASH,
            account: Account::new(INITIAL_CASH),
            execution: ReportExecution {
                bars: 0,
                last_bar: 0,
                peak: INITIAL_CASH,
                max_drawdown: 0.0,
                max_drawdown_pct: 0.0,
                days: BTreeMap::new(),
                extrema: Vec::new(),
                signals: BTreeMap::new(),
                entries: Vec::new(),
                exits: Vec::new(),
            },
            total,
        }
    }

    pub fn step(&mut self, bar: Bar, signal: Option<(Side, f64)>) -> Result<()> {
        let time = bar.end - 60;
        let mut filled = false;
        if let Some((source, side, reference, account_key)) = self.pending.take() {
            let direction = side.direction();
            let price = bar.open + direction * TICK_SIZE;
            let stop = reference - direction * TICK_SIZE;
            let risk = (price - stop) * direction;
            if risk <= 0.0 {
                return Err(invalid("reference stop crossed at observed entry open"));
            }
            self.position = Some(Position {
                side,
                entry_time: time,
                entry_price: price,
                account_key,
                stop,
                target: price + direction * risk * 1.5,
                mae: 0.0,
                mfe: 0.0,
                holding_bars: 0,
            });
            filled = true;
            self.execution.entries.push(Entry {
                time,
                source,
                side,
                index: self.execution.bars,
                raw_price: bar.open,
                price,
                initial_stop: stop,
                regular_hours: account::regular_hours(bar),
            });
            self.account.event(Step::Fill { time });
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
        let pre_equity = self.position.as_ref().map_or(self.cash, |position| {
            let mark = position.adverse_mark(self.cash, bar);
            match &protection {
                Some(fill) if fill.reason == "stop_loss" => {
                    mark.max(position.mark(self.cash, fill.raw_price))
                }
                _ => mark,
            }
        });
        let clock = Clock::new(bar);
        self.account.observe(
            &clock,
            self.position.as_ref(),
            self.cash,
            pre_equity,
            filled,
            signal.is_some(),
        )?;
        if let Some((side, _)) = signal {
            self.execution.signals.insert(time, self.execution.bars);
            if let Some(position) = &self.position {
                self.account.event(Step::Blocked {
                    time,
                    blocker: position.account_key.clone(),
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
                let slipped = protection.raw_price - position.side.direction() * TICK_SIZE;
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
            self.account.event(Step::Admission { time });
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
        self.account.observe(
            &clock,
            self.position.as_ref(),
            self.cash,
            post_equity,
            false,
            false,
        )?;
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
        self.execution.observe(bar, equity, self.total);
        json_line(
            self.out,
            ("BAR", time, self.cash, equity, held, self.pending.is_some()),
        )?;
        Ok(())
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
            entry_time: position.entry_time,
            raw_price,
            price,
            reason,
            gross,
            fee,
            net,
            cash: self.cash,
            mae: position.mae,
            mfe: position.mfe,
            holding_bars: position.holding_bars,
            protection,
        });
        self.account.event(Step::Settlement { time });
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
        if let Some(position) = &self.position {
            self.settle(
                bar,
                bar.close - position.side.direction() * TICK_SIZE,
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
                .expect("observed terminal curve sample") = (bar.end - 60, self.cash, drawdown);
        }
        if self.execution.bars != self.total || self.pending.is_some() {
            return Err(invalid("incomplete BBE75 report facts"));
        }
        Ok(ReportFacts {
            schema: "ati-bbe75-studio-facts.v1",
            execution: self.execution,
            account: self.account.finish(self.total)?,
        })
    }
}
