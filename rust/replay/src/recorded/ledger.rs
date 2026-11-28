//! Single-position MNQM5 ledger for the pinned BBE75 historical requests.

use std::io::Write;

use super::{Bar, Side};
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

    fn position(self) -> &'static str {
        match self {
            Self::Long => "LONG",
            Self::Short => "SHORT",
        }
    }
}

struct Position {
    side: Side,
    entry_time: i64,
    entry_price: f64,
    stop: f64,
    target: f64,
    mae: f64,
    mfe: f64,
}

impl Position {
    fn protective_fill(&self, bar: Bar) -> Option<(f64, &'static str)> {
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
            return Some((raw.clamp(bar.low, bar.high), "stop_loss"));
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
            let slipped = raw.clamp(bar.low, bar.high) - self.side.direction() * TICK_SIZE;
            let price = if is_short {
                slipped.min(target)
            } else {
                slipped.max(target)
            };
            return Some((price, "take_profit"));
        }
        None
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
    pending: Option<(i64, Side, f64)>,
    position: Option<Position>,
    cash: f64,
}

impl<'a, W: Write> Ledger<'a, W> {
    pub fn new(out: &'a mut W) -> Self {
        Self {
            out,
            pending: None,
            position: None,
            cash: INITIAL_CASH,
        }
    }

    pub fn step(&mut self, bar: Bar, signal: Option<(Side, f64)>) -> Result<()> {
        let time = bar.end - 60;
        if let Some((source, side, reference)) = self.pending.take() {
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
                stop,
                target: price + direction * risk * 1.5,
                mae: 0.0,
                mfe: 0.0,
            });
            json_line(self.out, ("FILL", time, price))?;
            json_line(self.out, ("ORDER_TERMINAL", time, "FILLED", true))?;
            if source >= time {
                return Err(invalid("recorded next-open order clock is not causal"));
            }
        }
        let was_flat = self.position.is_none();
        if let Some((side, _)) = signal {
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
            if let Some((raw, reason)) = position.protective_fill(bar) {
                let exit = if reason == "stop_loss" {
                    raw - position.side.direction() * TICK_SIZE
                } else {
                    raw
                };
                self.settle(bar.end, exit, reason)?;
            } else {
                json_line(self.out, ("EE_DECISION", bar.end, "NO_ACTION"))?;
            }
        }
        if let Some((side, reference)) = signal.filter(|_| was_flat) {
            json_line(
                self.out,
                ("OPPORTUNITY", bar.end, false, false, false, true),
            )?;
            json_line(self.out, ("RISK", time, true))?;
            json_line(self.out, ("ORDER", time, "SUBMITTED", 1))?;
            self.pending = Some((time, side, reference));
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
        json_line(
            self.out,
            ("BAR", time, self.cash, equity, held, self.pending.is_some()),
        )?;
        Ok(())
    }

    fn settle(&mut self, time: i64, price: f64, reason: &str) -> Result<()> {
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

    pub fn finish(&mut self, bar: Bar) -> Result<()> {
        if let Some(position) = &self.position {
            self.settle(
                bar.end,
                bar.close - position.side.direction() * TICK_SIZE,
                "flatten_at_end",
            )?;
        }
        Ok(())
    }
}
