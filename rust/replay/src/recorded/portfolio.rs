//! Shared-account execution for independently prepared market and signal streams.

use std::{
    cmp::Reverse,
    collections::{BTreeMap, BTreeSet, BinaryHeap},
    fs::{self, File},
    io::{BufReader, BufWriter, Read, Write},
    path::{Component, Path, PathBuf},
};

use chrono::DateTime;
use serde::Deserialize;
use serde_json::{Value, json};

use super::{
    Bar, Fingerprint, Side, account::date, historical::{Bars, read_plan, ready},
    read_market_series, single_clock::{self, lifecycle::TradingWindow, timeframe_width},
};
use crate::{Result, invalid, json_line};

const SCHEMA: &str = "ati-prepared-shared-account.v1";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Plan {
    schema: String,
    start: i64,
    end: i64,
    initial_cash: f64,
    max_open_positions: usize,
    max_daily_entries: Option<usize>,
    slippage_ticks: f64,
    #[serde(default)]
    hard_limits: HardLimits,
    #[serde(default)]
    entry_rules: Vec<EntryRule>,
    sources: Vec<Source>,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", rename_all_fields = "camelCase", deny_unknown_fields)]
enum EntryRule {
    MaxNotional { rule_id: String, maximum: f64 },
    TimeWindowGate { rule_id: String, windows: Vec<Value> },
}

enum CompiledRule<'a> {
    MaxNotional { id: &'a str, maximum: f64 },
    TimeWindowGate { id: &'a str, windows: Vec<TradingWindow> },
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct HardLimits {
    allow_short: Option<bool>,
    max_gross_leverage: Option<f64>,
    max_position_fraction: Option<f64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Source {
    symbol: String,
    timeframe: String,
    file: Option<PathBuf>,
    fingerprint: Option<Fingerprint>,
    point_value: f64,
    tick_size: f64,
    fee_per_contract: f64,
    #[serde(default)]
    signals: Vec<Signal>,
    workflow: Option<WorkflowSource>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct WorkflowSource {
    definition: Value,
    quantity: u32,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
enum Action {
    Buy,
    Sell,
    ExitLong,
    ExitShort,
}

impl Action {
    fn entry(self) -> Option<Side> {
        match self {
            Self::Buy => Some(Side::Long),
            Self::Sell => Some(Side::Short),
            _ => None,
        }
    }

    fn closes(self, side: Side) -> bool {
        match side {
            Side::Long => matches!(self, Self::Sell | Self::ExitLong),
            Side::Short => matches!(self, Self::Buy | Self::ExitShort),
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Buy => "BUY",
            Self::Sell => "SELL",
            Self::ExitLong => "EXIT_LONG",
            Self::ExitShort => "EXIT_SHORT",
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Signal {
    source_key: String,
    time: i64,
    action: Action,
    quantity: Option<u32>,
    reference_price: Option<f64>,
    stop_loss: Option<f64>,
    take_profit: Option<f64>,
}

struct Market<'a> {
    source: &'a Source,
    bars: Vec<Bar>,
    signals: BTreeMap<i64, Vec<&'a Signal>>,
}

#[derive(Default)]
struct State<'a> {
    mark: Option<f64>,
    pending: Option<&'a Signal>,
    exit_on_open: bool,
}

struct Position<'a> {
    signal: &'a Signal,
    side: Side,
    quantity: u32,
    entry_time: i64,
    price: f64,
}

#[derive(PartialEq, Eq, PartialOrd, Ord, Clone, Copy)]
enum Phase {
    Close,
    Open,
}

type Event = Reverse<(i64, Phase, usize, usize)>;

fn positive(value: f64) -> bool {
    value.is_finite() && value > 0.0
}

impl Plan {
    fn validate(&self) -> Result<()> {
        if self.schema != SCHEMA || !positive(self.initial_cash) || self.start >= self.end
            || [self.start, self.end].iter().any(|&time| DateTime::from_timestamp(time, 0).is_none())
            || self.sources.is_empty() || self.max_open_positions == 0 || self.max_daily_entries == Some(0)
            || !self.slippage_ticks.is_finite() || self.slippage_ticks < 0.0
            || [self.hard_limits.max_gross_leverage, self.hard_limits.max_position_fraction].into_iter()
                .flatten().any(|limit| !positive(limit))
        {
            return Err(invalid("invalid prepared shared-account plan"));
        }
        let (mut symbols, mut keys) = (BTreeSet::new(), BTreeSet::new());
        for source in &self.sources {
            if source.symbol.is_empty() || source.symbol.trim() != source.symbol
                || !symbols.insert(source.symbol.as_str()) || !positive(source.point_value) || !positive(source.tick_size)
                || !source.fee_per_contract.is_finite() || source.fee_per_contract < 0.0
                || timeframe_width(&source.timeframe).is_none()
            {
                return Err(invalid("invalid or repeated frozen portfolio instrument"));
            }
            if let Some(workflow) = &source.workflow {
                if workflow.quantity == 0 || !source.signals.is_empty() {
                    return Err(invalid("portfolio workflow requires a positive quantity and exclusive signal ownership"));
                }
            }
            for signal in &source.signals {
                let entry = signal.action.entry().is_some();
                if signal.source_key.is_empty() || !keys.insert(signal.source_key.as_str())
                    || signal.time <= self.start || signal.time > self.end
                    || (entry && signal.quantity.is_none_or(|value| value == 0))
                    || (!entry && (signal.quantity.is_some() || signal.stop_loss.is_some() || signal.take_profit.is_some()))
                    || signal.stop_loss.is_some_and(|value| !positive(value))
                    || signal.take_profit.is_some_and(|value| !positive(value))
                    || signal.reference_price.is_some_and(|value| !positive(value))
                {
                    return Err(invalid("invalid or repeated portfolio signal"));
                }
            }
        }
        Ok(())
    }

    fn programs(&self) -> Result<Vec<Option<single_clock::Program<'_>>>> {
        self.sources.iter().map(|source| {
            source.workflow.as_ref().map(|workflow| source.program(workflow)).transpose()
        }).collect()
    }

    fn compile_entry_rules(&self) -> Result<Vec<CompiledRule<'_>>> {
        self.entry_rules.iter().map(|rule| match rule {
            EntryRule::MaxNotional { rule_id, maximum } if !rule_id.is_empty() && positive(*maximum) => {
                Ok(CompiledRule::MaxNotional { id: rule_id, maximum: *maximum })
            }
            EntryRule::TimeWindowGate { rule_id, windows } if !rule_id.is_empty() && !windows.is_empty() => {
                let windows = windows.iter().map(TradingWindow::parse).collect::<Result<_>>()?;
                Ok(CompiledRule::TimeWindowGate { id: rule_id, windows })
            }
            _ => Err(invalid("invalid prepared portfolio entry rule")),
        }).collect()
    }

    fn read_files(&self, directory: &Path) -> Result<Vec<Vec<Bar>>> {
        let mut paths = BTreeSet::new();
        self.sources.iter().map(|source| {
            let file = source.file.as_deref().ok_or_else(|| invalid("missing frozen portfolio file"))?;
            let fingerprint = source.fingerprint.as_ref().ok_or_else(|| invalid("missing frozen portfolio fingerprint"))?;
            if !matches!(file.components().collect::<Vec<_>>().as_slice(), [Component::Normal(_)])
                || !paths.insert(file)
            {
                return Err(invalid("invalid or repeated frozen portfolio file"));
            }
            read_market_series(&directory.join(file), fingerprint, source.width(), self.end, source.tick_size)
        }).collect()
    }

    fn bind_market<'a>(&self, source: &'a Source, signals: &'a [Signal], mut bars: Vec<Bar>) -> Result<Market<'a>> {
        bars.drain(..bars.partition_point(|bar| bar.start < self.start));
        if bars.is_empty() {
            return Err(invalid(format!("no observed portfolio bars for {}", source.symbol)));
        }
        let mut by_clock: BTreeMap<_, Vec<_>> = BTreeMap::new();
        for signal in signals {
            if bars.binary_search_by_key(&signal.time, |bar| bar.end).is_err() {
                return Err(invalid("portfolio signal lacks an observed close"));
            }
            by_clock.entry(signal.time).or_default().push(signal);
        }
        Ok(Market { source, bars, signals: by_clock })
    }
}

impl Source {
    fn width(&self) -> i64 {
        timeframe_width(&self.timeframe).expect("validated portfolio timeframe")
    }

    fn program<'a>(&self, workflow: &'a WorkflowSource) -> Result<single_clock::Program<'a>> {
        let program = single_clock::compile(&workflow.definition)?;
        if program.source() != (self.symbol.as_str(), self.timeframe.as_str()) {
            return Err(invalid("portfolio workflow differs from its frozen market source"));
        }
        Ok(program)
    }

    fn generate(&self, program: single_clock::Program<'_>, bars: &[Bar], start: i64) -> Result<Vec<Signal>> {
        let quantity = self.workflow.as_ref().expect("a compiled source has a workflow").quantity;
        let mut signals = Vec::new();
        program.portfolio_signals(bars, start, |bar, occurrence, action, price| {
            let action = match action {
                "BUY" => Action::Buy,
                "SELL" => Action::Sell,
                "EXIT_LONG" => Action::ExitLong,
                "EXIT_SHORT" => Action::ExitShort,
                _ => return Err(invalid("unsupported portfolio workflow action")),
            };
            signals.push(Signal {
                source_key: format!("{}:{}:{}", self.symbol, bar.end, occurrence),
                time: bar.end,
                action,
                quantity: action.entry().map(|_| quantity),
                reference_price: Some(price),
                stop_loss: None,
                take_profit: None,
            });
            Ok(())
        })?;
        Ok(signals)
    }
}

fn grid_units(price: f64, tick: f64, up: bool) -> f64 {
    let units = price / tick;
    let nearest = units.round();
    let units = if (units - nearest).abs() <= 1e-9 { nearest } else { units };
    if up { units.ceil() } else { units.floor() }
}

fn protection(position: &Position<'_>, bar: Bar, tick: f64) -> Option<(f64, Option<f64>, &'static str)> {
    let short = position.side == Side::Short;
    for (stop, level) in [(true, position.signal.stop_loss), (false, position.signal.take_profit)] {
        let Some(level) = level else { continue };
        let check_high = stop == short;
        let units = grid_units(level, tick, check_high);
        let touched = if check_high { (bar.high / tick).round() >= units } else { (bar.low / tick).round() <= units };
        if touched {
            let open = (bar.open / tick).round();
            let crossed_on_open = if check_high { open >= units } else { open <= units };
            let order = units * tick;
            let raw = if crossed_on_open { bar.open } else { order };
            return Some((raw, (!stop).then_some(order), if stop { "stop_loss" } else { "take_profit" }));
        }
    }
    None
}

struct Account<'a> {
    plan: &'a Plan,
    markets: Vec<Market<'a>>,
    states: Vec<State<'a>>,
    positions: BTreeMap<usize, Position<'a>>,
    entry_rules: Vec<CompiledRule<'a>>,
    cash: f64,
    occupied: usize,
    confirmed: BTreeMap<i64, usize>,
    events: Vec<Value>,
    event_counts: BTreeMap<&'static str, usize>,
    trades: Vec<Value>,
    equity: Vec<Value>,
    gross: f64,
    fees: f64,
    peak: f64,
    max_drawdown: f64,
}

impl<'a> Account<'a> {
    fn new(plan: &'a Plan, markets: Vec<Market<'a>>, entry_rules: Vec<CompiledRule<'a>>) -> Self {
        let states = (0..markets.len()).map(|_| State::default()).collect();
        Self {
            plan, markets, states, entry_rules, positions: BTreeMap::new(), cash: plan.initial_cash, occupied: 0, confirmed: BTreeMap::new(),
            events: Vec::new(), event_counts: BTreeMap::new(), trades: Vec::new(), equity: Vec::new(),
            gross: 0.0, fees: 0.0, peak: plan.initial_cash, max_drawdown: 0.0,
        }
    }

    fn emit(&mut self, slot: usize, time: i64, kind: &'static str, signal: &Signal, facts: Value) {
        *self.event_counts.entry(kind).or_default() += 1;
        self.events.push(json!({"sequence":self.events.len()+1,"time":time,"symbol":self.markets[slot].source.symbol,
            "kind":kind,"sourceSignalKey":signal.source_key,"facts":facts}));
    }

    fn price(&self, slot: usize, raw: f64, buy: bool, limit: Option<f64>) -> Result<f64> {
        let tick = self.markets[slot].source.tick_size;
        let adverse = self.plan.slippage_ticks * tick;
        let mut price = if adverse == 0.0 { raw } else {
            grid_units(if buy { raw + adverse } else { raw - adverse }, tick, buy) * tick
        };
        if let Some(limit) = limit {
            price = if buy { price.min(limit) } else { price.max(limit) };
        }
        if !positive(price) {
            return Err(invalid("portfolio execution does not have a valid instrument price"));
        }
        Ok(price)
    }

    fn settle(&mut self, slot: usize, time: i64, raw: f64, limit: Option<f64>, reason: &'static str) -> Result<()> {
        let position = self.positions.remove(&slot).ok_or_else(|| invalid("portfolio settlement without holding"))?;
        if time <= position.entry_time {
            return Err(invalid("Historical position exit must be later than its entry."));
        }
        let price = self.price(slot, raw, position.side == Side::Short, limit)?;
        let source = self.markets[slot].source;
        let qty = f64::from(position.quantity);
        let gross = (price - position.price) * qty * position.side.direction() * source.point_value;
        let fee = 2.0 * source.fee_per_contract * qty;
        let net = gross - fee;
        if !net.is_finite() || !(self.cash + net).is_finite() {
            return Err(invalid("invalid portfolio settlement economics"));
        }
        self.cash += net;
        self.gross += gross;
        self.fees += fee;
        self.occupied -= 1;
        self.states[slot].exit_on_open = false;
        self.trades.push(json!({"symbol":source.symbol,"sourceSignalKey":position.signal.source_key,"side":position.side.position(),
            "quantity":position.quantity,"entryTime":position.entry_time,"exitTime":time,"entryPrice":position.price,"exitPrice":price,
            "pointValue":source.point_value,"grossPnl":gross,"commission":fee,"pnl":net,"exitReason":reason}));
        self.emit(slot, time, "EXIT", position.signal, json!({"reason":reason,"price":price,
            "quantity":position.quantity,"grossPnl":gross,"commission":fee,"netPnl":net,"balance":self.cash}));
        Ok(())
    }

    fn daily_limit_reached(&self, time: i64) -> bool {
        self.plan.max_daily_entries.is_some_and(|maximum| {
            self.confirmed.get(&time.div_euclid(86_400)).copied().unwrap_or(0) >= maximum
        })
    }

    fn on_signal(&mut self, slot: usize, bar: Bar, signal: &'a Signal, observed_position: Option<Side>) {
        let time = bar.end;
        self.emit(slot, time, "SIGNAL", signal, json!({"action":signal.action.name()}));
        if let Some(side) = observed_position {
            if self.positions.contains_key(&slot) && signal.action.closes(side) {
                self.states[slot].exit_on_open = true;
            }
            if signal.action.entry().is_some() {
                self.emit(slot, time, "BLOCK", signal, json!({"reason":"position_already_open"}));
            }
            return;
        }
        if signal.action.entry().is_none() {
            return;
        }
        let reason = if self.states[slot].pending.is_some() {
            Some("pending_order")
        } else if self.occupied >= self.plan.max_open_positions {
            Some("max_open_positions")
        } else if self.daily_limit_reached(time) {
            Some("daily_trade_limit")
        } else {
            None
        };
        if let Some(reason) = reason {
            self.emit(slot, time, "BLOCK", signal, json!({"reason":reason}));
            return;
        }
        let price = signal.reference_price.unwrap_or(bar.close);
        let quantity = f64::from(signal.quantity.expect("validated entry quantity"));
        for rule in &self.entry_rules {
            let (id, reason) = match rule {
                CompiledRule::MaxNotional { id, maximum } if (price * quantity).abs() > *maximum => (*id, "max_notional"),
                CompiledRule::TimeWindowGate { id, windows } if !windows.iter().any(|window| window.contains(bar)) => {
                    (*id, "time_window_gate")
                }
                _ => continue,
            };
            self.emit(slot, time, "BLOCK", signal, json!({"reason":reason,"ruleId":id}));
            return;
        }
        self.occupied += 1;
        self.states[slot].pending = Some(signal);
        self.emit(slot, time, "ORDER", signal, json!({"state":"SUBMITTED","quantity":signal.quantity}));
    }

    fn on_open(&mut self, slot: usize, bar: Bar) -> Result<()> {
        let Some(signal) = self.states[slot].pending.take() else { return Ok(()) };
        let side = signal.action.entry().ok_or_else(|| invalid("portfolio pending entry has no side"))?;
        let quantity = signal.quantity.ok_or_else(|| invalid("portfolio pending entry has no quantity"))?;
        let price = self.price(slot, bar.open, side == Side::Long, None)?;
        let direction = side.direction();
        let increment = self.markets[slot].source.tick_size;
        let rejected = if self.daily_limit_reached(bar.start) {
            Some("daily_trade_limit")
        } else if signal.stop_loss.is_some_and(|stop| (price - stop) * direction <= increment * 1e-9)
            || signal.take_profit.is_some_and(|target| (target - price) * direction <= increment * 1e-9)
        {
            Some("invalid_entry_protection")
        } else {
            self.exposure_rejection(slot, side, quantity, price)?
        };
        if let Some(reason) = rejected {
            self.occupied -= 1;
            self.emit(slot, bar.start, "ORDER_TERMINAL", signal, json!({"state":"REJECTED","reason":reason}));
        } else {
            if self.positions.insert(slot, Position { signal, side, quantity, entry_time: bar.start, price }).is_some() {
                return Err(invalid("portfolio entry overlaps an existing instrument lot"));
            }
            *self.confirmed.entry(bar.start.div_euclid(86_400)).or_default() += 1;
            self.emit(slot, bar.start, "FILL", signal, json!({"price":price,"quantity":quantity}));
            self.emit(slot, bar.start, "ORDER_TERMINAL", signal, json!({"state":"FILLED","reason":"entry_price_touched"}));
        }
        Ok(())
    }

    fn exposure_rejection(&self, slot: usize, side: Side, quantity: u32, price: f64) -> Result<Option<&'static str>> {
        let limits = &self.plan.hard_limits;
        if limits.allow_short == Some(false) && side == Side::Short {
            return Ok(Some("short_entries_prohibited"));
        }
        if limits.max_gross_leverage.is_none() && limits.max_position_fraction.is_none() {
            return Ok(None);
        }
        let (equity, gross) = self.mark_to_market()?;
        let proposed = f64::from(quantity) * price * self.markets[slot].source.point_value;
        if equity <= 0.0 || !proposed.is_finite() {
            return Ok(Some("invalid_entry_exposure_evidence"));
        }
        if limits.max_gross_leverage.is_some_and(|limit| gross + proposed > equity * limit) {
            return Ok(Some("maxGrossLeverage_exceeded"));
        }
        // There is at most one held lot for this instrument.
        if limits.max_position_fraction.is_some_and(|limit| proposed > equity * limit) {
            return Ok(Some("maxPositionFraction_exceeded"));
        }
        Ok(None)
    }

    fn mark_to_market(&self) -> Result<(f64, f64)> {
        let mut marked = self.cash;
        let mut gross = 0.0;
        for (&slot, position) in &self.positions {
            let market = self.markets[slot].source;
            let mark = self.states[slot].mark.ok_or_else(|| invalid("portfolio holding has no causal mark"))?;
            let quantity = f64::from(position.quantity);
            marked += (mark - position.price) * quantity * position.side.direction() * market.point_value;
            gross += mark * quantity * market.point_value;
        }
        if !marked.is_finite() || !gross.is_finite() {
            return Err(invalid("non-finite shared-account equity"));
        }
        Ok((marked, gross))
    }

    fn observe(&mut self, time: i64) -> Result<()> {
        let (marked, gross) = self.mark_to_market()?;
        self.peak = self.peak.max(marked);
        self.max_drawdown = self.max_drawdown.max(self.peak - marked);
        self.equity.push(json!({"time":time,"equity":marked,"balance":self.cash,"grossExposure":gross}));
        Ok(())
    }

    fn replay(mut self) -> Result<Value> {
        let mut pending: BinaryHeap<Event> = self.markets.iter().enumerate()
            .map(|(slot, market)| Reverse((market.bars[0].start, Phase::Open, slot, 0))).collect();
        let mut closes = Vec::new();
        let mut opens = Vec::new();
        while let Some(&Reverse((time, _, _, _))) = pending.peek() {
            closes.clear();
            opens.clear();
            // Finish every observed interval before admitting or filling any
            // order at an open on the same account clock.
            while pending.peek().is_some_and(|item| (item.0).0 == time && (item.0).1 == Phase::Close) {
                let Reverse((_, _, slot, row)) = pending.pop().expect("queued close");
                let bar = self.markets[slot].bars[row];
                let next = self.markets[slot].bars.get(row + 1).copied();
                let side = self.positions.get(&slot).map(|position| position.side);
                self.states[slot].mark = Some(bar.close);
                if let Some(position) = self.positions.get(&slot) {
                    if let Some((price, limit, reason)) = protection(position, bar, self.markets[slot].source.tick_size) {
                        self.settle(slot, time, price, limit, reason)?;
                    } else if next.is_none() {
                        self.settle(slot, time, bar.close, None, "flatten_at_end")?;
                    }
                }
                closes.push((slot, side, bar));
                if let Some(next) = next {
                    pending.push(Reverse((next.start, Phase::Open, slot, row + 1)));
                }
            }
            for &(slot, side, bar) in &closes {
                let Some(signals) = self.markets[slot].signals.remove(&time) else { continue };
                for signal in signals {
                    self.on_signal(slot, bar, signal, side);
                }
            }
            while pending.peek().is_some_and(|item| (item.0).0 == time && (item.0).1 == Phase::Open) {
                let Reverse((_, _, slot, row)) = pending.pop().expect("queued open");
                let bar = self.markets[slot].bars[row];
                self.states[slot].mark = Some(bar.open);
                // Only the opening print is known now, even when the row
                // contains the rest of the frozen bar.
                if let Some(position) = self.positions.get(&slot) {
                    let quote = Bar { high: bar.open, low: bar.open, ..bar };
                    if let Some((price, limit, reason)) = protection(position, quote, self.markets[slot].source.tick_size) {
                        self.settle(slot, time, price, limit, reason)?;
                    } else if self.states[slot].exit_on_open {
                        self.settle(slot, time, bar.open, None, "reverse_signal")?;
                    }
                }
                opens.push((slot, bar));
                pending.push(Reverse((bar.end, Phase::Close, slot, row)));
            }
            for &(slot, bar) in &opens {
                self.on_open(slot, bar)?;
            }
            self.observe(time)?;
        }
        for slot in 0..self.states.len() {
            if let Some(signal) = self.states[slot].pending.take() {
                self.occupied -= 1;
                self.emit(slot, self.plan.end, "ORDER_TERMINAL", signal, json!({"state":"END_OF_WINDOW","reason":"end_of_window"}));
            }
        }
        if self.occupied != 0 || !self.positions.is_empty() {
            return Err(invalid("portfolio terminal reservations or positions did not reconcile"));
        }
        let daily: BTreeMap<_, _> = self.confirmed.iter().map(|(&day, &count)| (date(day), count)).collect();
        Ok(json!({"schema":"ati-prepared-shared-account-report.v1","symbols":self.markets.iter().map(|market| &market.source.symbol).collect::<Vec<_>>(),
            "initialCash":self.plan.initial_cash,"endingCash":self.cash,"totalPnl":self.cash-self.plan.initial_cash,
            "grossPnl":self.gross,"commission":self.fees,"maxDrawdown":self.max_drawdown,"eventCounts":self.event_counts,
            "filledEntriesByUtcDate":daily,"events":self.events,"tradeList":self.trades,"equityCurve":self.equity}))
    }
}

pub fn run(manifest: &Path, output: &Path) -> Result<()> {
    let plan: Plan = serde_json::from_slice(&fs::read(manifest)?)?;
    plan.validate()?;
    let programs = plan.programs()?;
    let rules = plan.compile_entry_rules()?;
    let directory = manifest.parent().unwrap_or_else(|| Path::new("."));
    let rows = plan.read_files(directory)?;
    write_report(&plan, programs, rules, rows, output)
}

pub fn run_stream(output: &Path, source: impl Read) -> Result<()> {
    let mut wire = BufReader::new(source);
    let (plan, _) = read_plan::<Plan>(&mut wire)?;
    plan.validate()?;
    if plan.sources.iter().any(|source| source.file.is_some() || source.fingerprint.is_some()) {
        return Err(invalid("streamed portfolio sources cannot refer to local files"));
    }
    let programs = plan.programs()?;
    let rules = plan.compile_entry_rules()?;
    let pairs: Vec<_> = plan.sources.iter().map(|source| (&source.symbol, &source.timeframe)).collect();
    ready(format!("{}\n", json!({"schema":SCHEMA,"sources":pairs})).as_bytes())?;
    let rows = plan.sources.iter().map(|source| {
        let width = source.width();
        let latest_open = plan.end.checked_sub(width).ok_or_else(|| invalid("invalid portfolio window"))?;
        Bars::instrument(&mut wire, width, latest_open, source.tick_size).collect::<Result<Vec<_>>>()
    }).collect::<Result<Vec<_>>>()?;
    if wire.read(&mut [0])? != 0 {
        return Err(invalid("RUST_STUDIO_TRAILING_INPUT"));
    }
    write_report(&plan, programs, rules, rows, output)
}

fn write_report(plan: &Plan, programs: Vec<Option<single_clock::Program<'_>>>, rules: Vec<CompiledRule<'_>>,
                rows: Vec<Vec<Bar>>, output: &Path) -> Result<()> {
    let generated = plan.sources.iter().zip(&rows).zip(programs).map(|((source, bars), program)| {
        program.map(|program| source.generate(program, bars, plan.start)).transpose()
    }).collect::<Result<Vec<_>>>()?;
    let mut keys = BTreeSet::new();
    let markets = plan.sources.iter().zip(rows).zip(&generated).map(|((source, bars), signals)| {
        let signals = signals.as_deref().unwrap_or(&source.signals);
        if signals.iter().any(|signal| !keys.insert(signal.source_key.as_str())) {
            return Err(invalid("duplicate portfolio signal occurrence"));
        }
        plan.bind_market(source, signals, bars)
    }).collect::<Result<Vec<_>>>()?;
    let report = Account::new(plan, markets, rules).replay()?;
    let mut writer = BufWriter::new(File::create_new(output)?);
    json_line(&mut writer, report)?;
    writer.flush()?;
    Ok(())
}
