//! Shared-account execution for independently prepared market and signal streams.

use std::{
    borrow::Cow,
    cmp::Reverse,
    collections::{BTreeMap, BTreeSet, BinaryHeap},
    fs::{self, File},
    io::{BufReader, BufWriter, Read, Write},
    path::{Component, Path, PathBuf},
    sync::Arc,
};

use chrono::DateTime;
use serde::Deserialize;
use serde_json::{Value, json};

use super::{
    Bar, Fingerprint, Side, account::{date, market_close_day, market_day}, historical::{Bars, read_plan, ready},
    read_market_series, single_clock::{self, lifecycle::TradingWindows, timeframe_width},
};
use crate::{Result, invalid, json_line};

const SCHEMA: &str = "ati-prepared-shared-account.v1";

pub(super) mod account_risk;
mod backtest_report;
mod simulation_report;
mod studio_projection;
use account_risk::Action as Liquidation;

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
    account_rules: Option<account_risk::Rules>,
    studio_run_id: Option<String>,
    studio_chart_points: Option<usize>,
    studio_backtest: Option<backtest_report::Envelope>,
    studio_simulation: Option<simulation_report::Envelope>,
    #[serde(default)]
    compact_studio_output: bool,
    #[serde(default)]
    context_sources: Vec<ContextSource>,
    sources: Vec<Source>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ContextSource {
    symbol: String,
    timeframe: String,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", rename_all_fields = "camelCase", deny_unknown_fields)]
enum EntryRule {
    MaxNotional { rule_id: String, maximum: f64 },
    MaxOrderQuantity { rule_id: String, maximum: f64 },
    MaxSymbolPosition { rule_id: String, maximum: f64 },
    TimeWindowGate { rule_id: String, timezone: Option<String>, windows: Vec<Value> },
}

enum CompiledRule<'a> {
    MaxNotional { id: &'a str, maximum: f64 },
    QuantityLimit { id: &'a str, maximum: f64, reason: &'static str },
    TimeWindowGate { id: &'a str, windows: TradingWindows },
}

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct HardLimits {
    allow_short: Option<bool>,
    max_gross_leverage: Option<f64>,
    max_position_fraction: Option<f64>,
}

impl HardLimits {
    pub(super) fn valid(self) -> bool {
        [self.max_gross_leverage, self.max_position_fraction].into_iter().flatten().all(positive)
    }

    pub(super) fn rejects_short(self, side: Side) -> bool { self.allow_short == Some(false) && side == Side::Short }

    pub(super) fn measures_exposure(self) -> bool {
        self.max_gross_leverage.is_some() || self.max_position_fraction.is_some()
    }

    pub(super) fn exposure_rejection(self, equity: f64, gross: f64, proposed: f64) -> Option<&'static str> {
        if !positive(equity) || !positive(proposed) || !gross.is_finite() || gross < 0.0 {
            return Some("invalid_entry_exposure_evidence");
        }
        if self.max_gross_leverage.is_some_and(|limit| gross + proposed > equity * limit) {
            return Some("maxGrossLeverage_exceeded");
        }
        // This shared-account owner admits at most one held lot per symbol.
        if self.max_position_fraction.is_some_and(|limit| proposed > equity * limit) {
            return Some("maxPositionFraction_exceeded");
        }
        None
    }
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

#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Signal {
    source_key: String,
    time: i64,
    action: Action,
    quantity: Option<u32>,
    reference_price: Option<f64>,
    stop_loss: Option<f64>,
    take_profit: Option<f64>,
    feedback_reference: Option<String>,
    route: Option<single_clock::PortfolioRoute>,
}

struct Market<'a> {
    source: &'a Source,
    bars: Vec<Bar>,
    chart_fields: ChartFields,
    signals: BTreeMap<i64, Vec<&'a Signal>>,
    workflow: Option<single_clock::PortfolioReplay<'a>>,
}

type ChartFields = BTreeMap<i64, Box<serde_json::Map<String, Value>>>;

#[derive(Default)]
struct State<'a> {
    mark: Option<f64>,
    pending: Option<Cow<'a, Signal>>,
    exit_on_open: bool,
}

struct Position<'a> {
    signal: Cow<'a, Signal>,
    side: Side,
    quantity: u32,
    entry_time: i64,
    price: f64,
    liquidation: Option<Liquidation>,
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
            || self.studio_run_id.as_ref().is_some_and(|id| id.is_empty() || id.chars().any(char::is_control))
            || self.studio_chart_points.is_some_and(|n| self.studio_run_id.is_none() || !(100..=50_000).contains(&n))
            || self.studio_backtest.is_some() && self.studio_chart_points.is_none()
            || self.studio_simulation.is_some() && (self.studio_run_id.is_none() || self.studio_backtest.is_some())
            || self.compact_studio_output && self.studio_backtest.is_none() && self.studio_simulation.is_none()
            || !self.slippage_ticks.is_finite() || self.slippage_ticks < 0.0
            || !self.hard_limits.valid()
        {
            return Err(invalid("invalid prepared shared-account plan"));
        }
        if let Some(rules) = &self.account_rules {
            rules.validate(self.initial_cash)?;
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
        let mut series: BTreeSet<_> = self.sources.iter().map(|source| (source.symbol.as_str(), source.timeframe.as_str())).collect();
        for source in &self.context_sources {
            if source.symbol.is_empty() || source.symbol.trim() != source.symbol
                || timeframe_width(&source.timeframe).is_none()
                || !series.insert((source.symbol.as_str(), source.timeframe.as_str()))
            {
                return Err(invalid("invalid or repeated frozen portfolio context source"));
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
            EntryRule::MaxOrderQuantity { rule_id, maximum } | EntryRule::MaxSymbolPosition { rule_id, maximum }
                if !rule_id.is_empty() && positive(*maximum) =>
            {
                let reason = if matches!(rule, EntryRule::MaxOrderQuantity { .. }) { "max_order_quantity" }
                    else { "max_symbol_position" };
                Ok(CompiledRule::QuantityLimit { id: rule_id, maximum: *maximum, reason })
            }
            EntryRule::TimeWindowGate { rule_id, timezone, windows } if !rule_id.is_empty() => {
                let windows = TradingWindows::compile(timezone.as_deref().unwrap_or("America/New_York"), windows)?;
                Ok(CompiledRule::TimeWindowGate { id: rule_id, windows })
            }
            _ => Err(invalid("invalid prepared portfolio entry rule")),
        }).collect()
    }

    fn source_order(&self) -> impl Iterator<Item = (&str, &str)> {
        self.sources.iter().map(|source| (source.symbol.as_str(), source.timeframe.as_str()))
            .chain(self.context_sources.iter().map(|source| (source.symbol.as_str(), source.timeframe.as_str())))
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

    fn bind_market<'a>(&self, source: &'a Source, signals: &'a [Signal], mut bars: Vec<Bar>,
                       workflow: Option<single_clock::PortfolioReplay<'a>>) -> Result<Market<'a>> {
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
        Ok(Market { source, bars, chart_fields: ChartFields::new(), signals: by_clock, workflow })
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

    fn signal(&self, bar: Bar, occurrence: usize, signal: single_clock::PortfolioSignal) -> Result<Signal> {
        let action = match signal.action {
            "BUY" => Action::Buy,
            "SELL" => Action::Sell,
            "EXIT_LONG" => Action::ExitLong,
            "EXIT_SHORT" => Action::ExitShort,
            _ => return Err(invalid("unsupported portfolio workflow action")),
        };
        let quantity = self.workflow.as_ref().expect("a compiled source has a workflow").quantity;
        Ok(Signal {source_key:format!("{}:{}:{}",self.symbol,bar.end,occurrence),
            time:bar.end, action, quantity:action.entry().map(|_|quantity), reference_price:Some(signal.price),
            stop_loss:None,take_profit:None,feedback_reference:signal.feedback_reference,route:signal.route})
    }

    fn generate(&self, program: single_clock::Program<'_>, bars: &[Bar], start: i64) -> Result<Vec<Signal>> {
        let mut signals = Vec::new();
        program.portfolio_signals(bars, start, |bar, occurrence, action, price| {
            signals.push(self.signal(bar, occurrence, single_clock::PortfolioSignal {
                action, price, feedback_reference:None, route:None,
            })?);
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
        if let Some((raw, order)) = touched_level(level, bar, tick, check_high) {
            return Some((raw, (!stop).then_some(order), if stop { "stop_loss" } else { "take_profit" }));
        }
    }
    None
}

fn touched_level(level: f64, bar: Bar, tick: f64, check_high: bool) -> Option<(f64, f64)> {
    let units = grid_units(level, tick, check_high);
    let touched = if check_high { (bar.high / tick).round() >= units } else { (bar.low / tick).round() <= units };
    if !touched {
        return None;
    }
    let open = (bar.open / tick).round();
    let crossed_on_open = if check_high { open >= units } else { open <= units };
    let order = units * tick;
    Some((if crossed_on_open { bar.open } else { order }, order))
}

struct Account<'a> {
    plan: &'a Plan,
    markets: Vec<Market<'a>>,
    states: Vec<State<'a>>,
    positions: BTreeMap<usize, Position<'a>>,
    entry_rules: Vec<CompiledRule<'a>>,
    risk: Option<account_risk::State<'a>>,
    cash: f64,
    occupied: usize,
    confirmed: BTreeMap<i64, usize>,
    events: Vec<Value>,
    event_counts: BTreeMap<&'static str, usize>,
    trades: Vec<Value>,
    equity: Vec<Value>,
    studio: Option<studio_projection::Capture<'a>>,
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
            risk: plan.account_rules.as_ref().map(|rules| account_risk::State::new(rules, plan.initial_cash)),
            events: Vec::new(), event_counts: BTreeMap::new(), trades: Vec::new(), equity: Vec::new(),
            studio: plan.studio_run_id.as_deref().map(studio_projection::Capture::new),
            gross: 0.0, fees: 0.0, peak: plan.initial_cash, max_drawdown: 0.0,
        }
    }

    fn emit(&mut self, slot: usize, time: i64, kind: &'static str, signal: &Signal, facts: Value) {
        self.record(Some(slot), time, kind, Some(signal.source_key.as_str()), facts);
    }

    fn record(&mut self, slot: Option<usize>, time: i64, kind: &'static str, source: Option<&str>, facts: Value) {
        *self.event_counts.entry(kind).or_default() += 1;
        self.events.push(json!({"sequence":self.events.len()+1,"time":time,
            "symbol":slot.map(|s| self.markets[s].source.symbol.as_str()),
            "kind":kind,"sourceSignalKey":source,"facts":facts}));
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
        let mut trade = json!({"symbol":source.symbol,"sourceSignalKey":position.signal.source_key,"side":position.side.position(),
            "quantity":position.quantity,"entryTime":position.entry_time,"exitTime":time,"entryPrice":position.price,"exitPrice":price,
            "pointValue":source.point_value,"grossPnl":gross,"commission":fee,"pnl":net,"exitReason":reason});
        let mut facts = json!({"reason":reason,"price":price,
            "quantity":position.quantity,"grossPnl":gross,"commission":fee,"netPnl":net,"balance":self.cash});
        if let (Some(action), Some(risk)) = (position.liquidation, &self.risk) {
            trade["accountRiskRuleId"] = json!(risk.rule_id(action));
            facts["accountRiskRuleId"] = json!(risk.rule_id(action));
        }
        self.trades.push(trade);
        self.emit(slot, time, "EXIT", &position.signal, facts);
        Ok(())
    }

    fn daily_limit_reached(&self, time: i64) -> bool {
        self.plan.max_daily_entries.is_some_and(|maximum| {
            self.confirmed.get(&time.div_euclid(86_400)).copied().unwrap_or(0) >= maximum
        })
    }

    fn on_signal(&mut self, slot: usize, bar: Bar, signal: Cow<'a, Signal>, observed_position: Option<Side>) {
        let time = bar.end;
        let mut facts = signal.route.as_ref().map_or_else(||json!({}), |route|json!(route));
        facts["action"] = json!(signal.action.name());
        self.emit(slot, time, "SIGNAL", &signal, facts);
        if let Some(risk) = &self.risk
            && let Some(action) = risk.action()
            && signal.action.entry().is_some()
        {
            self.emit(slot, time, "BLOCK", &signal, json!({"reason":action.entry_block(),"ruleId":risk.rule_id(action)}));
            return;
        }
        if let Some(side) = observed_position {
            if self.positions.contains_key(&slot) && signal.action.closes(side) {
                self.states[slot].exit_on_open = true;
            }
            if signal.action.entry().is_some() {
                self.emit(slot, time, "BLOCK", &signal, json!({"reason":"position_already_open"}));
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
            self.emit(slot, time, "BLOCK", &signal, json!({"reason":reason}));
            return;
        }
        let price = signal.reference_price.unwrap_or(bar.close);
        let quantity = f64::from(signal.quantity.expect("validated entry quantity"));
        for rule in &self.entry_rules {
            let (id, reason) = match rule {
                CompiledRule::MaxNotional { id, maximum } if (price * quantity).abs() > *maximum => (*id, "max_notional"),
                CompiledRule::QuantityLimit { id, maximum, reason } if quantity > *maximum => (*id, *reason),
                CompiledRule::TimeWindowGate { id, windows } if !windows.allows(bar.start) => {
                    (*id, "time_window_gate")
                }
                _ => continue,
            };
            self.emit(slot, time, "BLOCK", &signal, json!({"reason":reason,"ruleId":id}));
            return;
        }
        self.occupied += 1;
        self.emit(slot, time, "ORDER", &signal, json!({"state":"SUBMITTED","quantity":signal.quantity}));
        self.states[slot].pending = Some(signal);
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
            self.emit(slot, bar.start, "ORDER_TERMINAL", &signal, json!({"state":"REJECTED","reason":reason}));
        } else {
            if self.positions.insert(slot, Position {
                signal:signal.clone(), side, quantity, entry_time: bar.start, price, liquidation: None,
            }).is_some() {
                return Err(invalid("portfolio entry overlaps an existing instrument lot"));
            }
            *self.confirmed.entry(bar.start.div_euclid(86_400)).or_default() += 1;
            if let Some(workflow) = &mut self.markets[slot].workflow {
                workflow.confirm_entry(&signal.source_key, signal.feedback_reference.as_deref())?;
            }
            self.emit(slot, bar.start, "FILL", &signal, json!({"price":price,"quantity":quantity}));
            self.emit(slot, bar.start, "ORDER_TERMINAL", &signal, json!({"state":"FILLED","reason":"entry_price_touched"}));
            self.check_marked_risk(Some(slot), bar, false, "post_fill")?;
        }
        Ok(())
    }

    fn exposure_rejection(&self, slot: usize, side: Side, quantity: u32, price: f64) -> Result<Option<&'static str>> {
        let limits = &self.plan.hard_limits;
        if limits.rejects_short(side) {
            return Ok(Some("short_entries_prohibited"));
        }
        if !limits.measures_exposure() {
            return Ok(None);
        }
        let (equity, gross) = self.mark_to_market()?;
        let proposed = f64::from(quantity) * price * self.markets[slot].source.point_value;
        Ok(limits.exposure_rejection(equity, gross, proposed))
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

    fn assess_risk(&mut self, slot: Option<usize>, bar: Bar, at_close: bool,
                   phase: &'static str, equity: f64) -> Option<(Liquidation, f64)> {
        let risk = self.risk.as_mut()?;
        let time = if at_close { bar.end } else { bar.start };
        let observation = risk.advance(account_risk::session(bar, at_close), equity, self.cash);
        if observation.changed {
            let mut facts = risk.snapshot();
            facts["balance"] = json!(self.cash);
            facts["equity"] = json!(equity);
            facts["phase"] = json!(phase);
            if let Some((action, threshold)) = observation.breach {
                facts["ruleId"] = json!(risk.rule_id(action));
                facts["threshold"] = json!(threshold);
            }
            self.record(slot, time, "ACCOUNT_RISK", None, facts);
        }
        if let Some((action, _)) = observation.breach {
            for position in self.positions.values_mut() {
                position.liquidation = Some(action);
            }
            let rule_id = self.risk.as_ref().expect("risk owner").rule_id(action);
            for symbol in 0..self.states.len() {
                if let Some(signal) = self.states[symbol].pending.take() {
                    self.occupied -= 1;
                    self.emit(symbol, time, "ORDER_TERMINAL", &signal,
                        json!({"state":"REJECTED","reason":action.entry_block(),"ruleId":rule_id}));
                }
            }
        }
        observation.breach
    }

    fn check_marked_risk(&mut self, slot: Option<usize>, bar: Bar, at_close: bool, phase: &'static str) -> Result<()> {
        if self.risk.is_some() {
            self.assess_risk(slot, bar, at_close, phase, self.mark_to_market()?.0);
        }
        Ok(())
    }

    fn forced_exit(&mut self, slot: usize, time: i64, price: f64) -> Result<bool> {
        let Some(position) = self.positions.get(&slot) else { return Ok(false) };
        let Some(action) = position.liquidation else { return Ok(false) };
        if time <= position.entry_time {
            return Ok(false);
        }
        self.settle(slot, time, price, None, action.liquidation())?;
        Ok(true)
    }

    fn on_close(&mut self, slot: usize, bar: Bar, last: bool) -> Result<()> {
        self.states[slot].mark = Some(bar.close);
        if !self.forced_exit(slot, bar.end, bar.close)?
            && let Some(position) = self.positions.get(&slot)
        {
            let market = self.markets[slot].source;
            let protection = protection(position, bar, market.tick_size);
            if self.risk.is_some() {
                // Observe one instrument's adverse range. Other lots keep the
                // most recent price actually observed before this inspection.
                let short = position.side == Side::Short;
                let scale = f64::from(position.quantity) * market.point_value * position.side.direction();
                let entry = position.price;
                let marked = self.mark_to_market()?.0;
                let other_equity = marked - (bar.close - entry) * scale;
                let adverse = if short { bar.high } else { bar.low };
                let mut equity = marked.min(other_equity + (adverse - entry) * scale);
                if let Some((stop, _, "stop_loss")) = protection {
                    equity = equity.max(other_equity + (stop - entry) * scale);
                }
                if let Some((action, threshold)) = self.assess_risk(Some(slot), bar, true, "intrabar", equity) {
                    let level = entry + (threshold - other_equity) / scale;
                    let (fill, _) = touched_level(level, bar, market.tick_size, short)
                        .ok_or_else(|| invalid("account liquidation threshold has no reachable executable tick"))?;
                    self.settle(slot, bar.end, fill, None, action.liquidation())?;
                    return self.check_marked_risk(Some(slot), bar, true, "close");
                }
            }
            if let Some((price, limit, reason)) = protection {
                self.settle(slot, bar.end, price, limit, reason)?;
            } else if last {
                self.settle(slot, bar.end, bar.close, None, "flatten_at_end")?;
            }
        }
        self.check_marked_risk(Some(slot), bar, true, "close")
    }

    fn observe(&mut self, time: i64, day: i64) -> Result<()> {
        let (marked, gross) = self.mark_to_market()?;
        self.peak = self.peak.max(marked);
        self.max_drawdown = self.max_drawdown.max(self.peak - marked);
        if let Some(studio) = &mut self.studio {
            studio.observe(time, day, marked, self.peak);
        } else {
            self.equity.push(json!({"time":time,"equity":marked,"balance":self.cash,"grossExposure":gross}));
        }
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
                let holding = self.positions.get(&slot).map(|position| single_clock::PortfolioHolding {
                    side:position.side, quantity:f64::from(position.quantity), route:position.signal.route.clone(),
                });
                let waiting = self.states[slot].pending.is_some();
                let exiting = self.states[slot].exit_on_open;
                self.on_close(slot, bar, next.is_none())?;
                closes.push((slot, row, holding, waiting, exiting, bar));
                if let Some(next) = next {
                    pending.push(Reverse((next.start, Phase::Open, slot, row + 1)));
                }
            }
            // A newly locked lot can still close on another print available
            // in this phase. Lots without a print keep the forced exit.
            if self.risk.is_some() {
                for &(slot, _, _, _, _, bar) in &closes {
                    if self.forced_exit(slot, time, bar.close)? {
                        self.check_marked_risk(Some(slot), bar, true, "close")?;
                    }
                }
            }
            for (slot, index, holding, waiting, exiting, bar) in &closes {
                let (slot, index, waiting, exiting, bar) = (*slot, *index, *waiting, *exiting, *bar);
                let market = &mut self.markets[slot];
                let side = holding.as_ref().map(|position|position.side);
                if let Some(workflow) = &mut market.workflow {
                    let observations = workflow.at_close(bar, index, holding.as_ref(), waiting, exiting)?;
                    let source = market.source;
                    for (occurrence, observation) in observations.into_iter().enumerate() {
                        let signal = source.signal(bar, occurrence, observation)?;
                        self.on_signal(slot, bar, Cow::Owned(signal), side);
                    }
                } else if let Some(signals) = market.signals.remove(&time) {
                    for signal in signals { self.on_signal(slot, bar, Cow::Borrowed(signal), side); }
                }
            }
            while pending.peek().is_some_and(|item| (item.0).0 == time && (item.0).1 == Phase::Open) {
                let Reverse((_, _, slot, row)) = pending.pop().expect("queued open");
                let market = &mut self.markets[slot];
                let bar = market.bars[row];
                // A fill at this open belongs to the next decision's feedback snapshot.
                if let Some(workflow) = &mut market.workflow { workflow.begin_bar(); }
                self.states[slot].mark = Some(bar.open);
                opens.push((slot, bar));
                pending.push(Reverse((bar.end, Phase::Close, slot, row)));
            }
            if let Some(&(_, bar)) = opens.first() {
                self.check_marked_risk(None, bar, false, "open")?;
            }
            for &(slot, bar) in &opens {
                // Only the opening print is known now, even when the row
                // contains the rest of the frozen bar.
                if !self.forced_exit(slot, time, bar.open)?
                    && let Some(position) = self.positions.get(&slot)
                {
                    let quote = Bar { high: bar.open, low: bar.open, ..bar };
                    if let Some((price, limit, reason)) = protection(position, quote, self.markets[slot].source.tick_size) {
                        self.settle(slot, time, price, limit, reason)?;
                    } else if self.states[slot].exit_on_open {
                        self.settle(slot, time, bar.open, None, "reverse_signal")?;
                    }
                }
                self.check_marked_risk(Some(slot), bar, false, "open")?;
            }
            if self.risk.is_some() {
                for &(slot, bar) in &opens {
                    if self.forced_exit(slot, time, bar.open)? {
                        self.check_marked_risk(Some(slot), bar, false, "open")?;
                    }
                }
            }
            for &(slot, bar) in &opens {
                self.on_open(slot, bar)?;
            }
            let day = opens.first().map(|(_, bar)| market_day(*bar))
                .or_else(|| closes.first().map(|(_, _, _, _, _, bar)| market_close_day(*bar)))
                .expect("an account clock has an observed market phase");
            self.observe(time, day)?;
        }
        for slot in 0..self.states.len() {
            if let Some(signal) = self.states[slot].pending.take() {
                self.occupied -= 1;
                self.emit(slot, self.plan.end, "ORDER_TERMINAL", &signal, json!({"state":"END_OF_WINDOW","reason":"end_of_window"}));
            }
        }
        if self.occupied != 0 || !self.positions.is_empty() {
            return Err(invalid("portfolio terminal reservations or positions did not reconcile"));
        }
        let daily: BTreeMap<_, _> = self.confirmed.iter().map(|(&day, &count)| (date(day), count)).collect();
        let mut report = json!({"schema":"ati-prepared-shared-account-report.v1","symbols":self.markets.iter().map(|market| &market.source.symbol).collect::<Vec<_>>(),
            "initialCash":self.plan.initial_cash,"endingCash":self.cash,"totalPnl":self.cash-self.plan.initial_cash,
            "grossPnl":self.gross,"commission":self.fees,"maxDrawdown":self.max_drawdown,"eventCounts":self.event_counts,
            "filledEntriesByUtcDate":daily,"events":self.events,"tradeList":self.trades,"equityCurve":self.equity});
        if let Some(risk) = &self.risk {
            report["accountRisk"] = risk.evidence();
        }
        if let Some(studio) = self.studio {
            report["studioProjection"] = studio.finish(self.plan, &self.markets, &report)?;
        }
        if self.plan.compact_studio_output {
            let projection = &mut report["studioProjection"];
            if projection.get("backtestReport").is_some() || projection.get("simulationReport").is_some() {
                projection.as_object_mut().expect("native Studio projection").retain(|key, _| matches!(key.as_str(),
                    "schemaVersion" | "lastPrimaryBarTime" | "backtestReport" | "simulationReport" | "simulationStress"));
                let keep_events = self.plan.studio_simulation.as_ref().is_some_and(|envelope| envelope.inline_stress.is_some());
                report.as_object_mut().expect("native shared report").retain(|key, _| matches!(key.as_str(),
                    "schema" | "symbols" | "studioProjection") || keep_events && key == "events");
            }
        }
        Ok(report)
    }
}

pub fn run(manifest: &Path, output: &Path) -> Result<()> {
    let plan: Plan = serde_json::from_slice(&fs::read(manifest)?)?;
    plan.validate()?;
    if !plan.context_sources.is_empty() {
        return Err(invalid("independent portfolio context sources require prepared data streams"));
    }
    let programs = plan.programs()?;
    let rules = plan.compile_entry_rules()?;
    let directory = manifest.parent().unwrap_or_else(|| Path::new("."));
    let rows = plan.read_files(directory)?;
    write_json(output, replay(&plan, programs, rules, rows, BTreeMap::new(), BTreeMap::new())?)
}

pub fn run_stream(output: &Path, source: impl Read) -> Result<()> {
    write_json(output, read_stream(source)?)
}

#[cfg(unix)]
pub(super) fn source_order(task: &Value) -> Result<Vec<(String, String)>> {
    let plan: Plan = serde_json::from_value(task.clone())?;
    plan.validate()?;
    Ok(plan.source_order().map(|(symbol, frame)| (symbol.to_owned(), frame.to_owned())).collect())
}

#[cfg(unix)]
pub(super) fn run_studio_stream(output: &Path, source: impl Read) -> Result<()> {
    let mut ledger = read_stream(source)?;
    let projection = &mut ledger["studioProjection"];
    let report = match projection.get_mut("backtestReport") {
        Some(report) => report.take(),
        None => projection["simulationReport"].take(),
    };
    if !report.is_object() {
        return Err(invalid("frozen portfolio task lacks a complete native Studio report"));
    }
    fs::create_dir(output)?;
    write_json(&output.join("studio-report.json"), report)?;
    if let Some(stress) = projection.get_mut("simulationStress") {
        write_json(&output.join("simulation-stress.json"), stress.take())?;
    }
    Ok(())
}

fn read_stream(source: impl Read) -> Result<Value> {
    let mut wire = BufReader::new(source);
    let (plan, _) = read_plan::<Plan>(&mut wire)?;
    plan.validate()?;
    if plan.sources.iter().any(|source| source.file.is_some() || source.fingerprint.is_some()) {
        return Err(invalid("streamed portfolio sources cannot refer to local files"));
    }
    let programs = plan.programs()?;
    let rules = plan.compile_entry_rules()?;
    let pairs: Vec<_> = plan.source_order().collect();
    ready(format!("{}\n", json!({"schema":SCHEMA,"sources":pairs})).as_bytes())?;
    let mut chart_fields = BTreeMap::new();
    let rows = plan.sources.iter().map(|source| {
        let width = source.width();
        let latest_open = plan.end.checked_sub(width).ok_or_else(|| invalid("invalid portfolio window"))?;
        let bars = Bars::instrument(&mut wire, width, latest_open, source.tick_size)
            .with_identity((&source.symbol, &source.timeframe));
        if plan.studio_backtest.is_none() {
            return bars.collect::<Result<Vec<_>>>();
        }
        let mut bars = bars.with_chart_fields();
        let mut fields = ChartFields::new();
        let rows = std::iter::from_fn(|| bars.next_frame()).map(|frame| {
            let frame = frame?;
            if let Some(additional) = frame.chart_fields {
                fields.insert(frame.bar.start, additional);
            }
            Ok(frame.bar)
        }).collect::<Result<Vec<_>>>()?;
        chart_fields.insert(source.symbol.as_str(), fields);
        Ok(rows)
    }).collect::<Result<Vec<_>>>()?;
    let contexts = plan.context_sources.iter().map(|source| {
        let width = timeframe_width(&source.timeframe).expect("validated context timeframe");
        let values = Bars::context(&mut wire, width, plan.end - 1)
            .with_identity((&source.symbol, &source.timeframe)).collect::<Result<Vec<_>>>()?;
        Ok(((source.symbol.as_str(), source.timeframe.as_str()), Arc::from(values)))
    }).collect::<Result<BTreeMap<_, _>>>()?;
    if wire.read(&mut [0])? != 0 {
        return Err(invalid("RUST_STUDIO_TRAILING_INPUT"));
    }
    replay(&plan, programs, rules, rows, contexts, chart_fields)
}

fn replay<'a>(plan: &'a Plan, programs: Vec<Option<single_clock::Program<'a>>>, rules: Vec<CompiledRule<'a>>,
             rows: Vec<Vec<Bar>>, mut contexts: BTreeMap<(&'a str, &'a str), Arc<[Bar]>>,
             mut chart_fields: BTreeMap<&str, ChartFields>) -> Result<Value> {
    let needed: BTreeSet<_> = programs.iter().flatten().flat_map(single_clock::Program::context_sources).collect();
    for (source, bars) in plan.sources.iter().zip(&rows) {
        let key = (source.symbol.as_str(), source.timeframe.as_str());
        if needed.contains(&key) {
            contexts.insert(key, Arc::from(bars.as_slice()));
        }
    }
    let mut generated = Vec::with_capacity(programs.len());
    let mut stateful = Vec::with_capacity(programs.len());
    for ((source, bars), program) in plan.sources.iter().zip(&rows).zip(programs) {
        if let Some(mut program) = program {
            for key in program.context_sources() {
                let data = contexts.get(&key).ok_or_else(|| invalid("missing independent portfolio ASOF source"))?;
                program.bind_context(key, data);
            }
            if program.stateful_portfolio() {
                generated.push(None);
                stateful.push(Some(single_clock::PortfolioReplay::new(program, bars, plan.start)?));
            } else {
                generated.push(Some(source.generate(program, bars, plan.start)?));
                stateful.push(None);
            }
        } else {
            generated.push(None);
            stateful.push(None);
        }
    }
    let mut keys = BTreeSet::new();
    let markets = plan.sources.iter().zip(rows).zip(&generated).zip(stateful)
        .map(|(((source, bars), signals), workflow)| {
            let signals = signals.as_deref().unwrap_or(&source.signals);
            if signals.iter().any(|signal| !keys.insert(signal.source_key.as_str())) {
                return Err(invalid("duplicate portfolio signal occurrence"));
            }
            let mut market = plan.bind_market(source, signals, bars, workflow)?;
            market.chart_fields = chart_fields.remove(source.symbol.as_str()).unwrap_or_default();
            Ok(market)
        }).collect::<Result<Vec<_>>>()?;
    Account::new(plan, markets, rules).replay()
}

fn write_json(output: &Path, report: Value) -> Result<()> {
    let mut writer = BufWriter::new(File::create_new(output)?);
    json_line(&mut writer, report)?;
    writer.flush()?;
    Ok(())
}
