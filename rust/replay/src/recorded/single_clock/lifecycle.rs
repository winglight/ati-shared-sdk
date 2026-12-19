//! Studio historical market order and position lifecycle.

#[path = "capacity.rs"]
pub(in crate::recorded) mod capacity;

mod exit_preview;
mod main_protection;

pub(super) use exit_preview::ExitPreview;

use std::{borrow::Cow, collections::{BTreeMap, BTreeSet, VecDeque}, io::Write};

use chrono::{DateTime, NaiveTime, TimeZone, Timelike, Utc};
use chrono_tz::{OffsetComponents, Tz};
use serde::Serialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{
    Result, invalid,
};

use super::{Execution, FillModel, decision::Signal, entry_risk::{self, EventBlackout, OrderMarketGuard, OrderSpacing, PositionBudget, Predicate, ReferenceDistance, SignalGuard},
    next_open::{Clock as NextOpen, Schedule}, session::{Liquidation, Policies}};
use super::super::{
    Bar, Side,
    account::{Account, AccountReceipt, Clock, PositionObservation, Step, market_day, regular_hours, utc_clock},
    ledger::{Entry, Exit, Protection, ReportExecution, protective_fill, quantize},
    portfolio::{HardLimits, account_risk},
    studio::{DayEquity, EntryRejection, OpenEntry, Source, TradeExecution, observed_data_days, prop::{self, Point, ReplayPath}, trade_row},
};

struct RollingTrueRange {
    period: usize,
    sums: VecDeque<f64>,
    previous: Option<Bar>,
    running: f64,
    value: Option<f64>,
}

impl RollingTrueRange {
    fn new(period: usize) -> Self {
        Self { period, sums: VecDeque::from([0.0]), previous: None, running: 0.0, value: None }
    }

    fn step(&mut self, bar: Bar) {
        // The exit engine uses a rolling mean of true range, seeded after the
        // first close. User-facing indicator ATR uses Wilder smoothing.
        if let Some(previous) = self.previous.replace(bar) {
            let mut range = bar.high - bar.low;
            let width = bar.end - bar.start;
            if width >= 86_400 || bar.start - previous.start <= 2 * width {
                range = range.max((bar.high - previous.close).abs()).max((bar.low - previous.close).abs());
            }
            self.running += range;
            self.sums.push_back(self.running);
            if self.sums.len() > self.period + 1 {
                self.sums.pop_front();
            }
            self.value = Some((self.running - self.sums[0]) / (self.sums.len() - 1) as f64);
        }
    }
}

enum HardStop {
    Atr { multiplier: f64 },
    Fixed(f64),
    Percent(f64),
    Reference { name: String, offset: f64 },
}

impl HardStop {
    fn distance(&self, price: f64, atr: Option<f64>) -> Option<f64> {
        match self {
            Self::Atr { multiplier, .. } => atr.map(|value| value * multiplier),
            Self::Fixed(points) => Some(*points),
            Self::Percent(fraction) => Some((price * fraction).abs()),
            Self::Reference { .. } => None,
        }
    }

    fn crossed_reason(&self) -> &'static str {
        match self {
            Self::Atr { .. } => "atr_hard_stop_crossed",
            Self::Fixed(_) => "hard_stop_crossed",
            Self::Percent(_) => "percent_hard_stop_crossed",
            Self::Reference { .. } => "reference_stop_crossed",
        }
    }

    fn reference(&self, levels: &Value, side: Side) -> Option<f64> {
        match self {
            Self::Reference { name, offset } => numeric(&levels[name]).map(|price| price - side.direction() * offset),
            _ => None,
        }
    }
}

struct ExitRules {
    stop: Option<(String, HardStop)>,
    target: Option<(String, ProfitTarget)>,
    break_even: Option<BreakEven>,
    trailing: Option<Trailing>,
    staged: Option<main_protection::Plan>,
    exits: Vec<(String, ConditionalExit)>,
    partials: Vec<PartialLevel>,
    reverse_rule: Option<ReverseRule>,
    decision_spec_id: Option<String>,
    stop_order_type: Option<String>,
    target_order_type: Option<String>,
}

struct ReverseRule { id: String, owner_only: bool, reduce_only: bool }

enum ProfitTarget {
    Rr(f64),
    Points { long: f64, short: f64 },
    Percent(f64),
    Atr { long: f64, short: f64 },
    Reference(String),
}

impl ProfitTarget {
    fn distance(&self, price: f64, side: Side, initial_risk: Option<f64>, initial_atr: Option<f64>) -> Option<f64> {
        match self {
            Self::Percent(percent) => Some((price * percent).abs()),
            Self::Rr(rr) => initial_risk.filter(|risk| *risk>0.0).map(|risk|risk*rr),
            Self::Points {long,short} => initial_risk.filter(|risk| *risk>0.0).map(|_|if side==Side::Long {*long}else{*short}),
            Self::Atr {long,short} => initial_risk.filter(|risk| *risk>0.0)
                .and(initial_atr).map(|atr| atr * if side==Side::Long {*long}else{*short}),
            Self::Reference(_) => None,
        }
    }

    fn reason(&self) -> &'static str {
        match self {
            Self::Percent(_) => "take_profit_percent",
            Self::Rr(_) => "take_profit_rr",
            Self::Points {..} => "take_profit_fixed_points",
            Self::Atr {..} => "take_profit_atr_multiple",
            Self::Reference(_) => "take_profit_reference_price",
        }
    }
}

struct BreakEven { rule: String, activate: f64, offset: f64 }

struct Trailing { rule: String, activate: f64, multiple: f64, risk_ratio: f64 }

struct PartialLevel { rule: String, trigger: PartialTrigger }

enum PartialTrigger {
    Rr { at: f64, fraction: f64 },
    Reference { name: String, quantity: f64 },
}

impl PartialLevel {
    fn evaluate(&self, index: usize, lot: &Lot, movement: f64, tick: f64) -> Option<ExitDecision<'_>> {
        if lot.triggered_partials.contains(&index) { return None; }
        let (reason, ratio) = match &self.trigger {
            PartialTrigger::Rr { at, fraction } => {
                if !lot.initial_risk.is_some_and(|risk| risk > 0.0 && movement / risk >= *at) { return None; }
                ("partial_take_profit", *fraction)
            }
            PartialTrigger::Reference { name, quantity } => {
                let Some(reference) = lot.order.references[name].as_f64() else {
                    return Some(ExitDecision::full("required_reference_take_profit_missing", &self.rule, 100));
                };
                let target = quantize(reference, tick, lot.side == Side::Short);
                let distance = (target - lot.entry_price) * lot.side.direction();
                if distance <= 0.0 {
                    return Some(ExitDecision::full("invalid_reference_take_profit", &self.rule, 100));
                }
                if movement < distance { return None; }
                ("partial_take_profit_reference_price", quantity.min(lot.quantity) / lot.quantity)
            }
        };
        Some(ExitDecision { partial: Some((Some(index), ratio)), ..ExitDecision::full(reason, &self.rule, 25) })
    }
}

struct ExitDecision<'a> {
    reason: &'static str,
    rule: &'a str,
    priority: u8,
    signal_index: Option<usize>,
    partial: Option<(Option<usize>, f64)>,
}

impl<'a> ExitDecision<'a> {
    fn full(reason: &'static str, rule: &'a str, priority: u8) -> Self {
        Self { reason, rule, priority, signal_index: None, partial: None }
    }
}

enum ConditionalExit {
    LossPoints(f64),
    MaxHolding { bars: u64, seconds: i64 },
    Unprofitable(u64),
    LowExcursion { bars: u64, minimum_rr: f64 },
    Giveback { activate_rr: f64, minimum_atr: f64, retained: f64 },
    TrendInvalidated { trigger: &'static str, timeframe: Option<String> },
}

impl ConditionalExit {
    fn triggered(&self, lot: &Lot, bar: Bar, atr: Option<f64>) -> Option<(&'static str, u8)> {
        let movement = (bar.close - lot.entry_price) * lot.side.direction();
        let mfe = (lot.watermark - lot.entry_price) * lot.side.direction();
        let initial_risk = lot.initial_risk.filter(|risk| *risk > 0.0);
        match self {
            Self::LossPoints(points) if movement <= -*points => Some(("max_unrealized_loss", 85)),
            Self::MaxHolding { bars, seconds } if lot.bars >= *bars || bar.end - lot.entry >= *seconds => Some(("time_stop_max_holding", 81)),
            Self::Unprofitable(bars) if lot.bars >= *bars && movement <= 0.0 => Some(("time_stop_not_profitable", 80)),
            Self::LowExcursion { bars, minimum_rr } if lot.bars >= *bars && initial_risk.is_some_and(|risk| mfe / risk < *minimum_rr) => {
                Some(("time_stop_mfe_below_rr", 82))
            }
            Self::Giveback { activate_rr, minimum_atr, retained } if initial_risk.is_some_and(|risk| movement / risk >= *activate_rr)
                && atr.is_some_and(|atr| mfe >= atr * minimum_atr) && movement <= mfe * retained => Some(("profit_giveback", 20)),
            Self::TrendInvalidated { .. } => Some(("trend_invalidation", 70)),
            _ => None,
        }
    }
}

impl Trailing {
    fn active(&self, lot: &Lot) -> bool {
        self.activate == 0.0 || lot.initial_risk.is_some_and(|risk| risk > 0.0
            && (lot.watermark - lot.entry_price) * lot.side.direction() / risk >= self.activate)
    }
}

impl ExitRules {
    fn terminal<'a>(&'a self, lot: &Lot, bar: Bar, atr: Option<f64>, hard_stop: Option<f64>,
                    signals: &[SourceSignal<'_>], adjustment: Option<&ProtectionAdjustment<'a>>, tick: f64)
        -> Option<ExitDecision<'a>>
    {
        let direction = lot.side.direction();
        let movement = (bar.close - lot.entry_price) * direction;
        let hard = self.stop.as_ref().and_then(|(id, rule)| {
            let is_reference = matches!(rule, HardStop::Reference { .. });
            if is_reference && lot.initial_stop.is_none() {
                return Some(ExitDecision::full("required_reference_stop_missing", id, 100));
            }
            hard_stop.filter(|price| (bar.close - price) * direction <= 0.0)
                .map(|_| ExitDecision::full(rule.crossed_reason(), id, if is_reference { 99 } else { 90 }))
        });
        let target = self.target.as_ref().and_then(|(id, target)| {
            if let ProfitTarget::Reference(name) = target {
                let resolved = reference_target(&lot.order, name, tick);
                if let Some(reason) = reference_target_error(resolved, lot.entry_price, lot.side) {
                    return Some(ExitDecision::full(reason, id, 100));
                }
                return resolved.filter(|price| (bar.close - *price) * direction >= 0.0)
                    .map(|_| ExitDecision::full(target.reason(), id, 40));
            }
            if matches!(target, ProfitTarget::Rr(_)) && self.trailing.is_some() { return None; }
            target.distance(lot.entry_price, lot.side, lot.initial_risk, lot.initial_atr)
                .filter(|distance| movement >= *distance).map(|_| ExitDecision::full(target.reason(), id, 40))
        });
        let partials = self.partials.iter().enumerate().filter_map(|(index, level)| level.evaluate(index, lot, movement, tick));
        let base = self.exits.iter().filter_map(|(id, rule)| rule.triggered(lot, bar, atr).map(|(reason, priority)| ExitDecision::full(reason, id, priority)))
            .chain(target).chain(partials).fold(hard, |best, candidate| {
                if best.as_ref().is_none_or(|prior| candidate.priority > prior.priority) { Some(candidate) } else { best }
            })
            .or_else(|| adjustment.and_then(|adjustment| adjustment.crossed(lot.side, bar.close))
                .map(|id| ExitDecision::full("stop_crossed", id, 95)));
        // The alternative signal passes rank against the no-signal exit, which
        // can already be a terminal decision from a marketable new stop.
        if base.as_ref().is_none_or(|decision| decision.priority < 75)
            && let Some(rule) = &self.reverse_rule
            && let Some(signal_index) = signals.iter().position(|signal| {
                let opposing = match lot.side {
                    Side::Long => matches!(signal.action, "SELL" | "EXIT_LONG"),
                    Side::Short => matches!(signal.action, "BUY" | "EXIT_SHORT"),
                };
                opposing && (!rule.owner_only || lot.order.route_owner.as_ref().is_some_and(|owner| signal.row["routeKey"] == owner.key))
            })
        {
            return Some(ExitDecision { signal_index: Some(signal_index),
                partial: rule.reduce_only.then_some((None, 0.5)), ..ExitDecision::full("reverse_signal", &rule.id, 75) });
        }
        base
    }

    fn protection_adjustment<'a>(&'a self, lot: &mut Lot, hard_stop: Option<f64>, bar: Bar, atr: Option<f64>,
                                average_volume: Option<f64>, tick: f64)
        -> Option<ProtectionAdjustment<'a>>
    {
        let close = bar.close;
        let direction = lot.side.direction();
        let up = lot.side == Side::Short;
        let trailing = self.trailing.as_ref().filter(|rule| rule.active(lot)).zip(atr);
        let hard = self.stop.as_ref().zip(hard_stop).map(|((rule, _), price)| StopAdjustment { rule, price, priority: 60 });
        let breakeven = self.break_even.as_ref().filter(|rule| lot.initial_risk.is_some_and(|risk| {
            risk > 0.0 && (close - lot.entry_price) * direction / risk >= rule.activate
        })).and_then(|rule| {
            let price = quantize(lot.entry_price + direction * rule.offset, tick, up);
            ((close - price) * direction > 0.0).then_some(StopAdjustment { rule: &rule.rule, price, priority: 35 })
        });
        let trail_stop = trailing.map(|(rule, atr)| StopAdjustment { rule: &rule.rule,
            price: quantize(lot.watermark - direction * atr * rule.multiple, tick, up), priority: 30 });
        let trail_target = trailing.map(|(rule, atr)| (rule.rule.as_str(), close + direction * atr * rule.multiple * rule.risk_ratio))
            .filter(|(_, price)| lot.target.is_none_or(|current| (price - current).abs() > 1e-12));
        let staged = self.staged.as_ref().and_then(|plan| plan.advance(lot, bar, atr, average_volume)
            .map(|price| StopAdjustment { rule: &plan.rule, price: quantize(price, tick, up), priority: 30 }));
        let selected = select_stop(lot, [hard, breakeven, trail_stop, staged].into_iter().flatten());
        if let Some(stop) = selected.filter(|stop| trail_target.is_none() || stop.priority != 30 || !lot.trailing_updated_stop) {
            Some(ProtectionAdjustment::Stop(stop))
        } else {
            trail_target.map(|(rule, price)| ProtectionAdjustment::Target { rule, price })
        }
    }
}

#[derive(Clone, Copy)]
struct StopAdjustment<'a> { rule: &'a str, price: f64, priority: u8 }

enum ProtectionAdjustment<'a> { Stop(StopAdjustment<'a>), Target { rule: &'a str, price: f64 } }

impl<'a> ProtectionAdjustment<'a> {
    fn crossed(&self, side: Side, close: f64) -> Option<&'a str> {
        match self {
            Self::Stop(stop) if (close - stop.price) * side.direction() <= 0.0 => Some(stop.rule),
            _ => None,
        }
    }

    fn apply(self, lot: &mut Lot) -> (&'static str, Option<&'a str>) {
        match self {
            Self::Stop(stop) => {
                let action = if lot.stop.replace(stop.price).is_some() { "MOVE_STOP" } else { "PLACE_STOP" };
                if stop.priority == 30 { lot.trailing_updated_stop = true; }
                (action, Some(stop.rule))
            }
            Self::Target { rule, price } => {
                let action = if lot.target.replace(price).is_some() { "MOVE_TAKE_PROFIT" } else { "PLACE_TAKE_PROFIT" };
                lot.trailing_updated_stop = false;
                (action, Some(rule))
            }
        }
    }
}

fn select_stop<'a>(lot: &Lot, candidates: impl IntoIterator<Item = StopAdjustment<'a>>) -> Option<StopAdjustment<'a>> {
    let direction = lot.side.direction();
    candidates.into_iter().filter(|candidate| lot.stop.is_none_or(|current| (candidate.price - current) * direction > 0.0))
        .max_by(|left, right| (left.price * direction).total_cmp(&(right.price * direction)).then(left.priority.cmp(&right.priority)))
}

struct TradingWindow {
    standard: (NaiveTime, NaiveTime),
    daylight: (NaiveTime, NaiveTime),
}

impl TradingWindow {
    fn parse(window: &Value) -> Result<Self> {
        Ok(Self {
            standard: (parse_clock(field(window, "startUtcStandard")?)?, parse_clock(field(window, "endUtcStandard")?)?),
            daylight: (parse_clock(field(window, "startUtcDaylight")?)?, parse_clock(field(window, "endUtcDaylight")?)?),
        })
    }

    fn contains_at(&self, clock: NaiveTime, daylight: bool) -> bool {
        let (start, end) = if daylight { self.daylight } else { self.standard };
        if start <= end {
            (start..=end).contains(&clock)
        } else {
            clock >= start || clock <= end
        }
    }
}

pub(in crate::recorded) struct TradingWindows {
    timezone: Tz,
    windows: Vec<TradingWindow>,
}

impl TradingWindows {
    pub(in crate::recorded) fn compile(timezone: &str, windows: &[Value]) -> Result<Self> {
        Ok(Self {
            timezone: timezone.parse().map_err(|_| invalid("invalid Studio trading window timezone"))?,
            windows: windows.iter().map(TradingWindow::parse).collect::<Result<_>>()?,
        })
    }

    fn compile_overlay(params: &Value) -> Result<Self> {
        let windows = params["windows"].as_array().ok_or_else(|| invalid("missing UTC risk windows"))?;
        let timezone = field(params, "timezone")?;
        let mut compiled = Self::compile(timezone, windows)?;
        let sessions = params["sessions"].as_array().ok_or_else(|| invalid("missing Studio trading sessions"))?;
        // The editor may persist selected sessions separately from custom UTC windows.
        for session in sessions {
            let local_windows: &[(&str, &str)] = match session.as_str() {
                Some("RTH") => &[("09:30", "16:00")],
                Some("ETH") => &[("18:00", "09:30"), ("16:00", "17:00")],
                _ => return Err(invalid("unsupported single-clock trading session")),
            };
            for &(open, close) in local_windows {
                let utc = |clock, month| -> Result<NaiveTime> {
                    let local = parse_clock(clock)?;
                    compiled.timezone.with_ymd_and_hms(2026, month, 15, local.hour(), local.minute(), 0)
                        .earliest().map(|time| time.to_utc().time())
                        .ok_or_else(|| invalid("invalid Studio local trading window"))
                };
                compiled.windows.push(TradingWindow {
                    standard: (utc(open, 1)?, utc(close, 1)?),
                    daylight: (utc(open, 7)?, utc(close, 7)?),
                });
            }
        }
        Ok(compiled)
    }

    fn clock(stamp: i64, timezone: Tz) -> (NaiveTime, bool) {
        let second = (stamp.rem_euclid(86_400) / 60 * 60) as u32;
        let clock = NaiveTime::from_num_seconds_from_midnight_opt(second, 0).expect("UTC day clock");
        let daylight = DateTime::from_timestamp(stamp, 0).is_some_and(|time| {
            time.with_timezone(&timezone).offset().dst_offset().num_seconds() != 0
        });
        (clock, daylight)
    }

    pub(in crate::recorded) fn allows(&self, stamp: i64) -> bool {
        let (clock, daylight) = Self::clock(stamp, self.timezone);
        self.windows.iter().any(|window| window.contains_at(clock, daylight))
    }
}

pub(in crate::recorded) fn time_window_metrics(params: &Value, stamp: i64) -> Result<(bool, Value)> {
    let timezone = params["timezone"].as_str().unwrap_or("America/New_York");
    let windows = params["windows"].as_array().ok_or_else(|| invalid("missing Studio risk windows"))?;
    let compiled = TradingWindows::compile(timezone, windows)?;
    let (clock, daylight) = TradingWindows::clock(stamp, compiled.timezone);
    let mut metrics = json!({"timeUtc":clock.format("%H:%M").to_string(),"timezone":timezone,"daylightSaving":daylight});
    let mut labels = Vec::with_capacity(windows.len());
    for (window, parsed) in windows.iter().zip(compiled.windows) {
        let (start, end) = if daylight { parsed.daylight } else { parsed.standard };
        let label = ["label", "windowId"].into_iter().find_map(|key| window[key].as_str().filter(|label| !label.is_empty()))
            .map(str::to_owned).unwrap_or_else(|| format!("{}-{}", start.format("%H:%M"), end.format("%H:%M")));
        if parsed.contains_at(clock, daylight) {
            metrics["matchedWindow"] = json!(label);
            return Ok((true, metrics));
        }
        labels.push(format!("{label}:{}-{}Z", start.format("%H:%M"), end.format("%H:%M")));
    }
    metrics["windowsUtc"] = json!(labels);
    Ok((false, metrics))
}

pub(in crate::recorded) fn cooldown_remaining(last_loss: Option<i64>, now: i64, seconds: f64) -> f64 {
    last_loss.map_or(0.0, |at| (seconds - (now-at) as f64).max(0.0))
}

#[derive(Clone, Copy)]
enum RiskEvaluation<'a> {
    Admission(Option<&'a str>),
    Candidate,
}

impl RiskEvaluation<'_> {
    fn candidate(self) -> bool { matches!(self, Self::Candidate) }
}

enum Risk {
    OpenPositions { rule:String,maximum:u64 },
    MarketClose { rule: String, position: bool },
    Daily { rule: String, maximum: u32 },
    Notional { rule: String, maximum: f64 },
    OrderQuantity { rule: String, maximum: f64 },
    ProductPosition { rule: String, limit: ProductPositionLimit },
    SymbolPosition { rule: String, maximum: f64 },
    Window { rule: String, windows: TradingWindows },
    EventBlackout { rule: String, blackout: EventBlackout },
    LossCooldown { rule: String, seconds: f64 },
    PerTrade { rule: String, limit: TradeRiskLimit },
    Predicate { rule: String, predicate: Predicate },
    ReferenceDistance { rule: String, distance: ReferenceDistance, order_scope: bool },
    PositionBudget { rule: String, budget: PositionBudget },
    OrderMarketGuard { rule: String, guard: OrderMarketGuard },
    SignalGuard { rule: String, guard: SignalGuard },
    OrderSpacing { rule: String, guard: OrderSpacing, phase_order: u8 },
}

struct ProductPositionLimit {
    maximum: Option<f64>,
    multipliers: BTreeMap<String, f64>,
    default_multiplier: Option<f64>,
    classification: String,
}

impl ProductPositionLimit {
    fn compile(params: &Value) -> Self {
        let positive = |value: &Value| value.as_f64().or_else(||value.as_str()?.parse().ok()).filter(|value|value.is_finite());
        Self {
            maximum: positive(&params["maxMiniEquivalent"]),
            multipliers: params["productMultipliers"].as_object().into_iter().flatten()
                .filter_map(|(root, value)|positive(value).map(|value|(root.clone(),value))).collect(),
            default_multiplier: positive(&params["defaultMultiplier"]),
            classification: params["classification"].as_str().filter(|value|!value.is_empty())
                .unwrap_or("local_guard").trim().to_ascii_lowercase(),
        }
    }

    fn product<'a>(&'a self, symbol: &'a str) -> (&'a str, Option<f64>) {
        let symbol = symbol.strip_prefix("FUT:").unwrap_or(symbol).trim();
        let root = self.multipliers.keys().filter(|root| {
            symbol == *root || symbol.strip_prefix(root.as_str()).is_some_and(|suffix| {
                let bytes = suffix.as_bytes();
                bytes.len() >= 2 && b"FGHJKMNQUVXZ".contains(&bytes[0])
                    && bytes[1..].iter().all(u8::is_ascii_digit)
            })
        }).max_by_key(|root| root.len()).map_or(symbol, String::as_str);
        (root, self.multipliers.get(root).copied().or(self.default_multiplier))
    }

    fn blocked(&self, symbol: &str, quantity: f64) -> bool {
        self.product(symbol).1.zip(self.maximum).is_some_and(|(multiplier, limit)| limit > 0.0 && quantity * multiplier > limit)
    }

    fn evidence(&self, id: &str, scope: &str, symbol: &str, quantity: f64) -> Value {
        let (product, multiplier) = self.product(symbol);
        let mut metrics = json!({"classification":self.classification,"product":product,
            "multiplier":multiplier,"maxMiniEquivalent":self.maximum});
        let (decision, action, reason) = if let Some((multiplier, _)) = multiplier.zip(self.maximum.filter(|limit| *limit > 0.0)) {
            metrics["quantity"] = json!(quantity);
            metrics["currentMiniEquivalent"] = json!(0.0);
            metrics["proposedMiniEquivalent"] = json!(quantity * multiplier);
            if self.blocked(symbol, quantity) { ("block", "BLOCK_ORDER", "position limit exceeded") }
            else { ("allow", "ALLOW", "position limit passed") }
        } else {
            ("not_evaluated", "NONE", "position limit requires a product multiplier and positive limit")
        };
        json!({"ruleId":id,"type":"position_limit","scope":scope,"decision":decision,"action":action,"reason":reason,"metrics":metrics})
    }
}

#[derive(Clone, Copy)]
enum RiskDistance { Fixed(f64), Atr(f64), ExitEngine }

#[derive(Clone, Copy)]
struct TradeRiskLimit { maximum: f64, distance: RiskDistance, multiplier: Option<f64>, session_budget: bool }

struct TradeRiskDecision { estimated: Option<f64>, maximum: f64, budget: Option<(f64, f64)>, owner_missing: bool }

impl TradeRiskDecision {
    fn blocked(&self) -> bool { self.owner_missing || self.estimated.is_none_or(|risk| risk > self.maximum) }
}

impl TradeRiskLimit {
    fn compile(params: &Value) -> Result<Self> {
        if params.as_object().is_none_or(|map| map.keys().any(|key| !matches!(key.as_str(),
            "maxRiskPerTrade" | "stopDistancePoints" | "atrMultiple" | "pointValue" | "riskBudgetScope")))
            || !(params["riskBudgetScope"].is_null() || params["riskBudgetScope"] == "remaining_session_after_fees") {
            return Err(invalid("unsupported risk-per-trade binding"));
        }
        let distance = if !params["stopDistancePoints"].is_null() {
            RiskDistance::Fixed(positive_number(params, "stopDistancePoints")?)
        } else if !params["atrMultiple"].is_null() {
            RiskDistance::Atr(positive_number(params, "atrMultiple")?)
        } else {
            RiskDistance::ExitEngine
        };
        let multiplier = params.get("pointValue").filter(|value| !value.is_null())
            .map(|_| positive_number(params, "pointValue")).transpose()?;
        Ok(Self { maximum: positive_number(params, "maxRiskPerTrade")?, distance, multiplier,
            session_budget: !params["riskBudgetScope"].is_null() })
    }
}

enum PendingOperand {
    Open, High, Low, Close, Volume, Missing, Reference(String),
}

impl PendingOperand {
    fn compile(path: &str) -> Result<Self> {
        Ok(match path {
            "market.open" => Self::Open,
            "market.high" => Self::High,
            "market.low" => Self::Low,
            "market.close" => Self::Close,
            "market.volume" => Self::Volume,
            "market.price" => Self::Missing,
            path if path.starts_with("signal.referenceLevels.") && path.len() > "signal.referenceLevels.".len() => {
                Self::Reference(path["signal.referenceLevels.".len()..].to_owned())
            }
            _ => return Err(invalid("unsupported pending-order risk operand")),
        })
    }

    fn value(&self, order: &EntryOrder, bar: Bar) -> Value {
        match self {
            Self::Open => json!(bar.open), Self::High => json!(bar.high), Self::Low => json!(bar.low),
            Self::Close => json!(bar.close), Self::Volume => json!(bar.volume), Self::Missing => Value::Null,
            Self::Reference(key) => order.references[key].clone(),
        }
    }
}

enum PendingRisk {
    Age { bars: Option<f64>, seconds: Option<f64> },
    Reference { left: PendingOperand, right: PendingOperand, operator: String },
}

pub(super) struct EntryPriceBounds {
    minimum: Option<String>,
    maximum: Option<String>,
}

impl EntryPriceBounds {
    pub(super) fn compile(raw: &Value) -> Result<Option<Self>> {
        if raw.is_null() { return Ok(None); }
        if raw["schemaVersion"] != "strategy-entry-price-bounds.v1" || raw.as_object().is_none_or(|object| {
            object.keys().any(|key| !matches!(key.as_str(), "schemaVersion" | "minSignalPath" | "maxSignalPath"))
        }) { return Err(invalid("invalid frozen entry price bounds contract")); }
        let reference = |key: &str| -> Result<Option<String>> {
            if raw[key].is_null() { return Ok(None); }
            let path = field(raw, key)?.strip_prefix("referenceLevels.")
                .filter(|path| path.as_bytes().first().is_some_and(|byte| byte.is_ascii_alphabetic() || *byte == b'_')
                    && path.bytes().all(|byte| byte.is_ascii_alphanumeric() || byte == b'_'))
                .ok_or_else(|| invalid("invalid entry price reference path"))?;
            Ok(Some(path.to_owned()))
        };
        let result = Self { minimum: reference("minSignalPath")?, maximum: reference("maxSignalPath")? };
        if result.minimum.is_none() && result.maximum.is_none() { return Err(invalid("entry price bounds require a frozen reference")); }
        Ok(Some(result))
    }

    fn excludes(&self, order: &EntryOrder, raw_open: f64) -> Result<bool> {
        let resolve = |name: &Option<String>| -> Result<Option<f64>> {
            name.as_ref().map(|key| order.references[key].as_f64().filter(|price| price.is_finite())
                .ok_or_else(|| invalid("strategy entry price reference must be a finite number"))).transpose()
        };
        let lower = resolve(&self.minimum)?;
        let upper = resolve(&self.maximum)?;
        if lower.zip(upper).is_some_and(|(lower, upper)| lower > upper) { return Err(invalid("strategy entry minimum price exceeds maximum price")); }
        Ok(lower.is_some_and(|lower| raw_open < lower) || upper.is_some_and(|upper| raw_open > upper))
    }
}

impl PendingRisk {
    fn compile(rule: &Value) -> Result<Self> {
        let params = &rule["params"];
        match rule["type"].as_str().or_else(|| rule["ruleType"].as_str()) {
            Some("pending_order_max_age") if params.as_object().is_some_and(|params| {
                params.keys().all(|key| matches!(key.as_str(), "maxBars" | "maxAgeBars" | "maxSeconds"))
            }) => {
                let bars = params.get("maxBars").or_else(|| params.get("maxAgeBars")).and_then(numeric);
                let seconds = numeric(&params["maxSeconds"]);
                if bars.is_none() && seconds.is_none() || bars.into_iter().chain(seconds).any(|value| value < 0.0) {
                    return Err(invalid("invalid pending-order age constraint"));
                }
                Ok(Self::Age { bars, seconds })
            }
            Some("pending_order_reference_invalidation") if params.as_object().is_some_and(|params| {
                params.keys().all(|key| matches!(key.as_str(), "reference" | "leftPath" | "rightPath" | "operator"))
            }) => {
                let operator = params["operator"].as_str().unwrap_or("lte");
                entry_risk::validate_comparison(operator)?;
                Ok(Self::Reference {
                    left: PendingOperand::compile(params["leftPath"].as_str().unwrap_or("market.price"))?,
                    right: PendingOperand::compile(params["rightPath"].as_str().unwrap_or("signal.referenceLevels.structureExtreme"))?,
                    operator: operator.to_owned(),
                })
            }
            _ => Err(invalid("unsupported pending-order risk rule")),
        }
    }

    fn cancellation(&self, order: &EntryOrder, bar: Bar, index: usize) -> Option<&'static str> {
        match self {
            Self::Age { bars, seconds } => (bars.is_some_and(|maximum| (index.saturating_sub(order.source_index) as f64) >= maximum)
                || seconds.is_some_and(|maximum| ((bar.start - order.source_time) as f64) >= maximum)).then_some("pending order expired"),
            Self::Reference { left, right, operator } => {
                let left = left.value(order, bar);
                let right = right.value(order, bar);
                entry_risk::compare(&left, operator, &right).then_some("pending order reference invalidated")
            }
        }
    }
}

enum PositionRisk {
    Age { rule: String, seconds: f64 },
    UnrealizedLoss { rule: String, maximum: f64 },
}

impl PositionRisk {
    fn exit(&self, age: f64, pnl: f64) -> Option<(String,String)> {
        match self {
            Self::Age {rule,seconds} if age>=*seconds => Some((rule.clone(),format!(
                "position age {}s reaches max {}s",risk_amount(age),risk_amount(*seconds)))),
            Self::UnrealizedLoss {rule,maximum} if pnl<= -*maximum => Some((rule.clone(),format!(
                "unrealized PnL {} breaches max loss {}",risk_amount(pnl),risk_amount(*maximum)))),
            _ => None,
        }
    }
}

impl Risk {
    fn compile_effective(spec: &Value) -> Result<(Vec<Self>, Vec<PositionRisk>)> {
        let groups = spec["rules"].as_object().ok_or_else(|| invalid("missing effective risk groups"))?;
        let mut rules = Vec::new();
        for (scope, group) in groups {
            let group = group.as_array().ok_or_else(|| invalid("invalid effective risk group"))?;
            for rule in group.iter().filter(|rule| rule["enabled"] != false) {
                let rule_type = field(rule, "type")?;
                let (phase, subject) = match (scope.as_str(), rule_type) {
                    ("preEntry", _) => ("pre_trade", "strategy_portfolio"),
                    ("order", _) => ("pre_trade", "order_intent"),
                    ("position", "max_position_age" | "max_unrealized_loss" | "no_overnight_positions") => ("continuous", "position_group"),
                    ("position", _) => ("pre_trade", "position_group"),
                    ("account", "period_loss_limit" | "equity_floor" | "period_profit_objective" | "best_period_ratio") => continue,
                    ("pendingOrder", _) => continue,
                    _ => return Err(invalid(format!("unsupported effective risk scope {scope}"))),
                };
                rules.push(json!({"ruleId":rule["ruleId"],"ruleType":rule_type,"params":rule["params"],
                    "action":rule["action"].as_str().unwrap_or("block"),"hardConstraint":rule["hardConstraint"]!=false,
                    "phase":phase,"subjectScope":subject}));
            }
        }
        Self::compile(&json!({"schemaVersion":"strategy-risk-overlay.v3","enabled":spec["enabled"],"rules":rules}))
    }

    fn compile(config: &Value) -> Result<(Vec<Self>,Vec<PositionRisk>)> {
        if config["schemaVersion"] != "strategy-risk-overlay.v3" {
            return Err(invalid("unsupported single-clock risk version"));
        }
        if config["enabled"] == false {
            return Ok((Vec::new(),Vec::new()));
        }
        let rules = config["rules"].as_array().ok_or_else(|| invalid("missing single-clock risk rules"))?;
        let mut result = Vec::new();
        let mut position = Vec::new();
        for rule in rules {
            if rule["enabled"] == false {
                continue;
            }
            let id = field(rule, "ruleId")?.to_owned();
            let params = &rule["params"];
            if rule["phase"] == "pending_order" && rule["subjectScope"] == "order_intent" { continue; }
            if rule["ruleType"] == "no_overnight_positions" { continue; }
            if rule["ruleType"] == "market_close_protection" {
                result.push(Self::MarketClose { rule:id, position:rule["subjectScope"] == "position_group" });
                continue;
            }
            if rule["phase"] == "continuous" && rule["subjectScope"] == "position_group"
                && rule["action"]=="block" && rule["hardConstraint"]==true {
                position.push(match field(rule,"ruleType")? {
                    "max_position_age" if keys(params,&["maxAgeSeconds"]) =>
                        PositionRisk::Age {rule:id,seconds:positive_number(params,"maxAgeSeconds")?},
                    "max_unrealized_loss" if keys(params,&["maxUnrealizedLoss"]) =>
                        PositionRisk::UnrealizedLoss {rule:id,maximum:positive_number(params,"maxUnrealizedLoss")?},
                    _ => return Err(invalid(format!("unsupported single-clock position risk rule {id}"))),
                });
                continue;
            }
            if rule["phase"] != "pre_trade" || rule["action"] != "block" || rule["hardConstraint"] != true {
                return Err(invalid("unsupported single-clock risk phase"));
            }
            let compiled = match (field(rule, "ruleType")?, field(rule, "subjectScope")?) {
                ("max_open_positions", "position_group") if keys(params, &["maxOpenPositions"]) => {
                    Self::OpenPositions { rule:id, maximum:positive_integer(params,"maxOpenPositions")? }
                }
                ("daily_trade_limit", "strategy_portfolio") if keys(params, &["maxTradesPerDay"]) => {
                    let maximum = positive_integer(params, "maxTradesPerDay")?;
                    Self::Daily { rule: id, maximum: maximum.try_into()? }
                }
                ("cooldown_after_realized_loss", "strategy_portfolio") if keys(params, &["cooldownSeconds"]) => {
                    Self::LossCooldown {rule:id,seconds:positive_number(params,"cooldownSeconds")?}
                }
                ("max_notional", "order_intent") if keys(params, &["maxNotional"]) => {
                    Self::Notional { rule: id, maximum: positive_number(params, "maxNotional")? }
                }
                ("max_risk_per_trade", "order_intent") => Self::PerTrade { rule: id, limit: TradeRiskLimit::compile(params)? },
                (kind @ ("slippage_guard" | "stale_quote_reject" | "limit_price_band"), "order_intent") =>
                    Self::OrderMarketGuard { rule: id, guard: OrderMarketGuard::compile(kind, params).expect("recognized order guard") },
                ("duplicate_order_guard", "order_intent") | ("cooldown_after_order", "order_intent") =>
                    Self::OrderSpacing { rule: id, guard: OrderSpacing::compile(params), phase_order: 1 },
                ("cooldown_after_order", "strategy_portfolio") =>
                    Self::OrderSpacing { rule: id, guard: OrderSpacing::compile(params), phase_order: 0 },
                ("cooldown_after_order", "position_group") =>
                    Self::OrderSpacing { rule: id, guard: OrderSpacing::compile(params), phase_order: 2 },
                ("feature_predicate_gate", "strategy_portfolio") => Self::Predicate {rule:id,predicate:Predicate::compile(params)?},
                ("event_blackout_gate", "strategy_portfolio") => Self::EventBlackout {rule:id,blackout:EventBlackout::compile(params)},
                (kind @ ("loss_streak_gate" | "market_data_freshness_gate" | "regime_filter_gate"), "strategy_portfolio") =>
                    Self::SignalGuard { rule: id, guard: SignalGuard::compile(kind, params).expect("recognized signal guard") },
                ("reference_stop_distance_band", scope @ ("strategy_portfolio" | "order_intent")) =>
                    Self::ReferenceDistance {rule:id,distance:ReferenceDistance::compile(params),order_scope:scope=="order_intent"},
                ("risk_budget_position_sizing", "order_intent") => Self::PositionBudget {rule:id,budget:PositionBudget::compile(params)},
                ("position_limit", "order_intent" | "position_group") => {
                    Self::ProductPosition { rule:id, limit:ProductPositionLimit::compile(params) }
                }
                ("max_order_quantity","order_intent") if keys(params,&["maxQuantity"]) => {
                    Self::OrderQuantity {rule:id,maximum:positive_number(params,"maxQuantity")?}
                }
                ("max_symbol_position","position_group") if keys(params,&["maxSymbolPosition"]) => {
                    Self::SymbolPosition {rule:id,maximum:positive_number(params,"maxSymbolPosition")?}
                }
                ("time_window_gate", "strategy_portfolio") if keys(params, &["timezone", "sessions", "windows"]) => {
                    let windows = TradingWindows::compile_overlay(params)?;
                    Self::Window { rule: id, windows }
                }
                _ => return Err(invalid(format!("unsupported single-clock risk rule {id}"))),
            };
            result.push(compiled);
        }
        result.sort_by_key(|risk| match risk {
            Self::Notional {..} | Self::OrderQuantity {..} | Self::ProductPosition {..} | Self::PerTrade {..} | Self::ReferenceDistance {order_scope:true,..}
                | Self::PositionBudget {..} | Self::OrderMarketGuard {..} => 1,
            Self::SymbolPosition {..} => 2,
            Self::OrderSpacing {phase_order, ..} => *phase_order,
            _ => 0,
        });
        Ok((result,position))
    }
}

pub(super) struct Events {
    pub(super) entry_rejections: Vec<EntryRejection>,
    pub(super) session_entry_cancellations: Vec<(i64, &'static str)>,
    pub(super) events: Vec<Value>,
    pub(super) trades: Vec<Value>,
    pub(super) observations: Option<AccountReceipt>,
    pub(super) prop_path: Option<ReplayPath>,
    pub(super) research_observation: Option<super::research_session::Observation>,
    pub(super) days: Option<DayEquity>,
    pub(super) filled: bool,
    pub(super) sources: Vec<(usize, Source)>,
}

impl Events {
    fn record_source(&mut self, occurrence: usize, source: Source) {
        if let Some((_,previous)) = self.sources.iter_mut().find(|(_,observed)|observed.key == source.key) {
            *previous = source;
        } else {
            self.sources.push((occurrence,source));
        }
    }
}

pub(super) struct OpenBar {
    events: Events,
    filled: bool,
}

#[derive(Clone, Copy)]
pub(super) struct PositionSnapshot {
    pub(super) quantity: f64,
    pub(super) pending_entry: bool,
    pub(super) pending_exit: bool,
}

struct EntryOrder {
    source_time: i64,
    source_index: usize,
    source_occurrence: usize,
    source_key: String,
    id: String,
    side: Side,
    symbol: String,
    feedback_reference: Option<String>,
    next_open: Option<NextOpen>,
    required_exit: Option<usize>,
    references: Value,
    effective_stop: Option<Value>,
    model_limit_price: Option<f64>,
    candidate_atr: Option<f64>,
    route_owner: Option<super::routing::Ownership>,
    #[cfg(feature = "studio-script")]
    producer_node_id: Option<String>,
}

fn reference_target(order: &EntryOrder, name: &str, tick: f64) -> Option<f64> {
    order.references[name].as_f64().filter(|raw| *raw != 0.0)
        .map(|raw| quantize(raw, tick, order.side == Side::Short))
}

fn reference_target_error(target: Option<f64>, price: f64, side: Side) -> Option<&'static str> {
    match target {
        None => Some("required_reference_take_profit_missing"),
        Some(target) if (target - price) * side.direction() <= 0.0 => Some("invalid_reference_take_profit"),
        _ => None,
    }
}

impl NextOpen {
    fn parse(metadata: Option<&BTreeMap<&str, &super::ScalarValue>>, time: i64) -> Result<Option<Self>> {
        let Some(metadata) = metadata else { return Ok(None) };
        let contract = metadata.get("nextBarOpenContract").map(|value| value.as_scalar());
        let epoch = metadata.get("expectedNextBarOpenEpoch").and_then(|value| super::numeric(value));
        Self::from_metadata(contract, epoch, time)
    }

    fn from_metadata(contract: Option<crate::formula::Scalar<'_>>, epoch: Option<f64>, time: i64) -> Result<Option<Self>> {
        use crate::formula::Scalar;
        let exact = match contract {
            None | Some(Scalar::Null) => return Ok(None),
            Some(Scalar::Text("exact_next_open.v1")) => true,
            Some(Scalar::Text("next_observed_open.v1")) => false,
            _ => return Err(invalid("exact_next_bar_open_contract_invalid")),
        };
        let epoch = epoch.filter(|epoch| epoch.is_finite() && *epoch >= time as f64)
            .ok_or_else(|| invalid("exact_next_bar_open_clock_invalid"))?;
        Ok(Some(Self { epoch, exact }))
    }
}

#[derive(Clone)]
struct SourceSignal<'a> {
    row: Value,
    key: String,
    action: &'static str,
    symbol: &'a str,
    timestamp: i64,
    next_open: Option<NextOpen>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct SignalIdentity<'a> {
    run_id: &'a str,
    signal: &'a Signal<'a>,
}

fn serialize_signal_key(run_id: &str, signal: &Signal<'_>, bytes: &mut Vec<u8>) -> Result<()> {
    SignalIdentity { run_id, signal }.serialize(
        &mut serde_json::Serializer::with_formatter(bytes, SpacedJson))?;
    Ok(())
}

fn rehashed_signal(run_id: &str, signal: &Value, bytes: &mut Vec<u8>) -> Result<String> {
    bytes.clear();
    json!({"runId":run_id,"signal":signal}).serialize(&mut serde_json::Serializer::with_formatter(&mut *bytes,SpacedJson))?;
    Ok(format!("{:x}",Sha256::digest(ascii_json(std::str::from_utf8(bytes)?).as_bytes())))
}

#[derive(Default)]
pub(super) struct WorkflowGuards<'a, 'workflow> {
    pub(super) volatility: Option<&'a (Vec<&'static str>, Value)>,
    pub(super) trend: Option<&'a super::trend_guard::Guard<'workflow>>,
}

impl<'a> SourceSignal<'a> {
    fn new(mut signal: Signal<'a>, run_id: Option<&str>, time: i64, bytes: &mut Vec<u8>, retain_exit: bool) -> Result<Self> {
        let next_open = NextOpen::parse(signal.metadata.as_ref(), time)?;
        signal.timestamp = Cow::Owned(signal.timestamp.replace('T', " "));
        bytes.clear();
        if let Some(run_id) = run_id {
            serialize_signal_key(run_id, &signal, bytes)?;
        } else {
            serde_json::to_writer(&mut *bytes, &signal)?;
            bytes.extend_from_slice(b":0");
        }
        let key = format!("{:x}", Sha256::digest(ascii_json(std::str::from_utf8(bytes)?).as_bytes()));
        let row = if matches!(signal.action, "BUY" | "SELL") || retain_exit { serde_json::to_value(&signal)? } else { Value::Null };
        Ok(Self { row, key, action: signal.action, symbol: signal.symbol, timestamp: time, next_open })
    }

    fn reject_workflow_entry(&mut self, reason: &str) {
        self.row["_runtimeRiskInputAction"] = json!(self.action);
        self.row["action"] = json!("HOLD");
        self.row["side"] = json!("HOLD");
        self.row["reason"] = json!(reason);
        self.action = "HOLD";
    }

    fn bind_daily(&mut self, daily: super::daily_clock::Row, label: i64, owner: &super::daily_clock::Owner,
                  run_id: Option<&str>, bytes: &mut Vec<u8>) -> Result<()> {
        if !daily.bind_signal(&mut self.row, label, owner) {
            return Ok(());
        }
        self.timestamp = daily.available;
        self.next_open = daily.expected.map(|epoch| NextOpen {epoch:epoch as f64, exact:true});
        self.key = if let Some(run_id) = run_id {
            rehashed_signal(run_id, &self.row, bytes)?
        } else {
            bytes.clear();
            serde_json::to_writer(&mut *bytes, &self.row)?;
            bytes.extend_from_slice(b":0");
            format!("{:x}", Sha256::digest(ascii_json(std::str::from_utf8(bytes)?).as_bytes()))
        };
        Ok(())
    }

    fn entry_side(&self) -> Option<Side> {
        match self.action {
            "BUY" => Some(Side::Long),
            "SELL" => Some(Side::Short),
            _ => None,
        }
    }

    fn bind_schedule(&mut self, schedule: &Schedule, run_id: Option<&str>, time: i64, bytes: &mut Vec<u8>) -> Result<Option<Value>> {
        if self.entry_side().is_none() { return Ok(None); }
        let changed = matches!(schedule, Schedule::Observed) && self.next_open.is_none_or(|next| next.exact);
        let binding = schedule.bind(&mut self.row, &mut self.next_open, time)?;
        if !changed && binding.is_none() { return Ok(None); }
        if let Some(run_id) = run_id {
            self.key = rehashed_signal(run_id,&self.row,bytes)?;
        }
        Ok(binding)
    }

    fn order(mut self, source_time: i64, source_occurrence: usize, index: usize,
             simulation: bool, side: Side, requires_feedback: bool) -> Result<EntryOrder> {
        let feedback_reference = if requires_feedback {
            Some(self.row["metadata"]["executionFeedbackRef"].as_str()
                .filter(|reference| super::feedback::valid_reference(reference))
                .ok_or_else(|| invalid("execution_feedback_ref_invalid"))?.to_owned())
        } else {
            None
        };
        if simulation {
            self.row["sourceSignalKey"] = json!(self.key);
            self.row["barIndex"] = json!(index);
        }
        let payload = json!({
            "kind": "entry", "signal": self.row, "barIndex": index,
            "timestamp": utc_clock(source_time).replace("+00:00", "Z"),
        });
        let digest = format!("{:x}", Sha256::digest(payload.to_string()));
        let references = self.row.get_mut("referenceLevels").map(Value::take).unwrap_or_default();
        let effective_stop = self.row.get("effectiveStopPrice").filter(|value| !value.is_null()).cloned();
        let route_owner = self.row["routeKey"].as_str().zip(self.row["routeEpisodeId"].as_str())
            .map(|(key,episode)| super::routing::Ownership {key:key.to_owned(),episode:episode.to_owned()});
        Ok(EntryOrder {
            source_time, source_index: index, source_occurrence, source_key: self.key,
            id: format!("pending-entry-{}", &digest[..16]), side, symbol: self.symbol.to_owned(),
            feedback_reference, next_open: self.next_open, required_exit: None, references, effective_stop,
            model_limit_price: self.row["entryPrice"].as_f64(),
            candidate_atr: self.row["metadata"]["candidateAtr20"].as_f64(),
            route_owner,
            #[cfg(feature = "studio-script")]
            producer_node_id: self.row["producerNodeId"].as_str().map(str::trim).filter(|id| !id.is_empty()).map(str::to_owned),
        })
    }
}

struct SpacedJson;

impl serde_json::ser::Formatter for SpacedJson {
    fn begin_array_value<W: ?Sized + Write>(&mut self, writer: &mut W, first: bool) -> std::io::Result<()> {
        if first { Ok(()) } else { writer.write_all(b", ") }
    }

    fn begin_object_key<W: ?Sized + Write>(&mut self, writer: &mut W, first: bool) -> std::io::Result<()> {
        self.begin_array_value(writer, first)
    }

    fn begin_object_value<W: ?Sized + Write>(&mut self, writer: &mut W) -> std::io::Result<()> {
        writer.write_all(b": ")
    }
}

pub(in crate::recorded) fn ascii_json(value: &str) -> Cow<'_, str> {
    use std::fmt::Write as _;

    if value.is_ascii() {
        return Cow::Borrowed(value);
    }
    let mut output = String::with_capacity(value.len());
    for character in value.chars() {
        if character.is_ascii() {
            output.push(character);
        } else {
            for part in character.encode_utf16(&mut [0; 2]) {
                write!(output, "\\u{part:04x}").expect("write to string");
            }
        }
    }
    Cow::Owned(output)
}

struct Lot {
    entry: i64,
    entry_raw: f64,
    entry_price: f64,
    quantity: f64,
    initial_quantity: f64,
    side: Side,
    initial_stop: Option<f64>,
    initial_risk: Option<f64>,
    initial_atr: Option<f64>,
    stop: Option<f64>,
    target: Option<f64>,
    opening_range_trail_active: bool,
    watermark: f64,
    trailing_updated_stop: bool,
    protection: Option<main_protection::State>,
    triggered_partials: BTreeSet<usize>,
    mae: f64,
    mfe: f64,
    bars: u64,
    order: EntryOrder,
    index: usize,
    regular_hours: bool,
    model_exit: Option<exit_preview::AppliedExit>,
}

struct PendingExit { id: Option<String>, reason: &'static str, rule: Option<String>, next_open: Option<NextOpen>, quantity: f64, source_index: usize }

impl Lot {
    #[cfg(feature = "studio-script")]
    fn script_position(&self, track_lot: bool) -> Value {
        let owner = self.order.route_owner.as_ref();
        let mut position = json!({"symbol":self.order.symbol,"isFlat":false,
            "side":self.side.position().to_ascii_lowercase(),"quantity":self.quantity,
            "entryPrice":self.entry_price,"entryTime":utc_clock(self.entry),
            "ownerRouteKey":owner.map(|owner| &owner.key),"entryRouteEpisodeId":owner.map(|owner| &owner.episode),
            "entryProducerNodeId":self.order.producer_node_id});
        if track_lot { position["lotId"] = json!(self.order.id); }
        position
    }

    fn open_entry(&self) -> OpenEntry {
        OpenEntry {source:self.order.source_time,occurrence:self.order.source_occurrence,
            filled_at:self.entry,side:self.side,price:self.entry_price,quantity:self.quantity}
    }

    fn fill_receipt(&self) -> Entry {
        Entry {time:self.entry,source:self.order.source_time,source_occurrence:self.order.source_occurrence,
            index:self.index,raw_price:self.entry_raw,price:self.entry_price,quantity:self.initial_quantity,
            side:self.side,initial_stop:self.initial_stop,regular_hours:self.regular_hours}
    }

    fn observe_excursion(&mut self, price: f64) {
        let movement = (price - self.entry_price) * self.side.direction();
        self.mae = self.mae.max(-movement);
        self.mfe = self.mfe.max(movement);
    }

    fn observation(&self, point_value: f64) -> PositionObservation<'_> {
        PositionObservation { side: self.side, entry_price: self.entry_price, quantity: self.quantity, point_value,
            source_key: &self.order.source_key }
    }

    fn mark(&self, cash: f64, price: f64, point_value: f64) -> f64 {
        cash + (price - self.entry_price) * self.quantity * self.side.direction() * point_value
    }

    fn adverse_price(&self, bar: Bar) -> f64 {
        if self.side == Side::Long { bar.low } else { bar.high }
    }
}

pub(in crate::recorded) struct Ledger<'a> {
    perpetual_replay: Option<&'a super::crypto::PerpetualReplay>,
    exit: ExitRules,
    risk: Vec<Risk>,
    position_risk: Vec<PositionRisk>,
    pending_risk: Vec<PendingRisk>,
    entry_price_bounds: Option<&'a EntryPriceBounds>,
    entry_geometry: bool,
    minute_matching: bool,
    opening_range: Option<&'a super::opening_range::Protection>,
    opening_range_atr: Option<super::technical::PineAtr>,
    opening_range_atr_value: Option<f64>,
    next_open_schedule: Option<&'a Schedule>,
    daily_clock_owner: Option<&'a super::daily_clock::Owner>,
    prepaid_source_fee: Option<f64>,
    same_open_reentry: bool,
    cash_session_rule: bool,
    capacity: Option<capacity::CapacityBook>,
    multilot: bool,
    existing_quantity: f64,
    existing_cost: f64,
    reservations: usize,
    cash_session: Option<&'a super::cash_session::Schedule>,
    entry_budget: super::entry_budget::Ledger<'a>,
    market_close: Option<&'a super::market_close::Rules>,
    first_market_close: Option<&'a super::market_close::Policy>,
    atr: Option<RollingTrueRange>,
    atr_period: usize,
    pub(super) average_volume: Option<f64>,
    candidate_entry_atr: bool,
    candidate_risk_distance: Option<RiskDistance>,
    counts: BTreeMap<i64, u32>,
    lot: Option<Lot>,
    pending_entry: Option<EntryOrder>,
    pending_exit: Option<PendingExit>,
    score_start: i64,
    closed_trades: usize,
    run_id: Option<&'a str>,
    scored_bars: usize,
    terms: Execution,
    cash: f64,
    last_realized_loss: Option<i64>,
    entry_order_times: BTreeMap<String, DateTime<Utc>>,
    account: Option<Account>,
    account_limits: Option<account_risk::State<'a>>,
    exposure_limits: HardLimits,
    session_policy: Option<&'a Policies>,
    requested_end: Option<i64>,
    flatten_at_end: bool,
    latest_account_trigger: Option<Value>,
    prop_path: Option<ReplayPath>,
    research_equity: bool,
    research_close: Option<i64>,
    feedback: Option<super::feedback::Ledger>,
    days: BTreeMap<i64, (usize, f64)>,
    identity_json: Vec<u8>,
    pub(super) projected_model: bool,
    backtest_shadow: bool,
    pub(super) execution: Option<ReportExecution>,
    pub(super) report_risk: Option<&'a Value>,
}

impl<'a> Ledger<'a> {
    pub(super) fn source_owned(workflow: &Value, start: i64, plan: &'a super::report::Plan,
                               owner: &super::source_pine::Contract) -> Result<Self> {
        let expected_point_value = if plan.request["symbols"][0] == "MNQ" { 2.0 } else { 20.0 };
        if plan.execution.point_value != expected_point_value {
            return Err(invalid("source_execution_point_value_mismatch"));
        }
        let exit = json!({"schemaVersion":"strategy-exit-lifecycle.v3","rules":[]});
        let run_id = match plan.mode() {
            super::SignalTraceTask::Backtest { run_id } => Some(run_id),
            super::SignalTraceTask::Simulation { .. } => None,
        };
        let mut ledger = Self::compile(workflow, None, start, run_id, plan.execution, false, false, Some(&exit))?;
        ledger.execution = Some(ReportExecution::new(plan.execution.initial_cash));
        ledger.bind_policy(plan)?;
        ledger.prepaid_source_fee = Some(owner.fee_per_side);
        Ok(ledger)
    }

    pub(super) fn source_position(&self) -> Option<super::source_pine::Position> {
        self.lot.as_ref().map(|lot| super::source_pine::Position { entered:lot.entry, side:lot.side, price:lot.entry_price })
    }

    pub(super) fn open_entries(&self) -> Vec<OpenEntry> {
        match &self.capacity {
            Some(book) => book.open_entries(),
            None => self.lot.iter().map(Lot::open_entry).collect(),
        }
    }

    pub(super) fn source_bar(&mut self, state: &mut super::source_pine::State, owner: &super::source_pine::Contract,
                             symbol: &'a str, bar: Bar, fixed_quantity: bool,
                             mut scoring: Option<&mut super::source_score::Ledger>) -> Result<Events> {
        if let Some(score) = scoring.as_deref_mut() {
            score.before_bar(bar, self.cash, self.source_position(), self.terms.point_value)?;
        }
        let mut result = self.open_bar(bar)?.events;
        if let Some(fill) = state.old_protection(self.source_position(), bar)? {
            self.settle(&mut result, bar, fill.time, fill.price, fill.reason, Some("source-pine-atr-bracket"), None)?;
        }
        if let Some(lot) = &mut self.lot {
            lot.observe_excursion(bar.close);
            lot.bars += 1;
        }
        let close_equity = self.lot.as_ref().map_or(self.cash, |lot| lot.mark(self.cash, bar.close, self.terms.point_value));
        let decision = if scoring.as_ref().is_some_and(|score| score.exhausts_at(close_equity)) {
            super::source_pine::Decision::default()
        } else {
            state.close(self.source_position(), bar)?
        };
        let entry = decision.entry.map(|side| {
            let action = if side == Side::Long { "BUY" } else { "SELL" };
            let row = json!({"action":action,"side":side.position(),"intent":"OPEN",
                "quantity":if fixed_quantity {json!(1.0)} else {json!(1)},"orderType":"MKT",
                "timestamp":utc_clock(bar.start).replace('T'," "),"symbol":symbol,"producerNodeId":"source-pine-ema-reclaim",
                "metadata":{"sourceExecutionContractHash":owner.contract_hash,"sourceExecutionHistoryBindingHash":owner.history_binding_hash}});
            let key = if let Some(run_id) = self.run_id {
                rehashed_signal(run_id, &row, &mut self.identity_json)?
            } else {
                self.identity_json.clear();
                serde_json::to_writer(&mut self.identity_json, &row)?;
                self.identity_json.extend_from_slice(b":0");
                format!("{:x}", Sha256::digest(ascii_json(std::str::from_utf8(&self.identity_json)?).as_bytes()))
            };
            result.events.push(json!(["SIGNAL",bar.start,self.scored_bars,action,symbol,key]));
            Ok::<_,Box<dyn std::error::Error>>((side,SourceSignal {row,key,action,symbol,timestamp:bar.start,next_open:None}))
        }).transpose()?;
        let clock = self.account.is_some().then(|| Clock::new(bar));
        if let Some(clock) = &clock {
            let adverse = self.lot.as_ref().map_or(self.cash, |lot|lot.mark(self.cash,
                lot.adverse_price(bar), self.terms.point_value));
            self.account_phase(&mut result, clock, bar, bar, adverse, false, false, entry.is_some())?;
        }
        if let Some(fill) = &decision.exit {
            self.settle(&mut result, bar, fill.time, fill.price, fill.reason, Some("source-pine-atr-bracket"), None)?;
        } else if entry.is_some() && self.lot.is_some() {
            self.settle(&mut result, bar, bar.end, bar.close, "source_reverse", Some("source-pine-entry-reversal"), None)?;
        }
        let entry_suppressed = entry.is_some() && scoring.as_ref().is_some_and(|score| score.exhausts_at(self.cash));
        if let Some((side, source)) = entry.filter(|_| !entry_suppressed) {
            self.advance_entry_candidate(&mut result, bar, source, side, 0, true, true, false)?;
        }
        state.after_close(self.source_position(), decision);
        let equity = self.lot.as_ref().map_or(self.cash, |lot| lot.mark(self.cash, bar.close, self.terms.point_value));
        if let Some(clock) = &clock {
            let filled = result.filled && self.lot.is_some();
            let risk_bar = if filled { Bar {open:bar.close,high:bar.close,low:bar.close,..bar} } else { bar };
            let adverse = self.lot.as_ref().map_or(self.cash, |lot|lot.mark(self.cash,
                lot.adverse_price(risk_bar), self.terms.point_value));
            self.account_phase(&mut result, clock, bar, risk_bar, adverse, true, filled, false)?;
        }
        if let Some(score) = scoring {
            score.after_bar(bar, self.cash, equity, &result.events, &result.trades, entry_suppressed)?;
        }
        self.observe_equity(bar, None, equity);
        self.scored_bars += 1;
        Ok(result)
    }

    pub(super) fn finish_source_observations(&mut self) -> Result<Option<super::super::account::AccountReceipt>> {
        self.account.take().map(|account| account.finish(self.scored_bars)).transpose()
    }

    pub(super) fn source_accounting(&self, owner: &super::source_pine::Contract, bar: Bar) -> Value {
        let position = self.lot.as_ref();
        let mut accounting = json!({"schemaVersion":"source-execution-accounting.v1",
            "contractHash":owner.contract_hash,"bindingHash":owner.history_binding_hash,"lastTimestamp":utc_clock(bar.end),
            "cash":self.cash,"equity":position.map_or(self.cash, |lot|lot.mark(self.cash,bar.close,self.terms.point_value)),
            "openEntryCommission":position.map_or(0.0, |_| owner.fee_per_side),
            "positionQuantity":position.map_or(0.0, |lot|lot.quantity),"positionSide":position.map(|lot|lot.side.position()),
            "entryPrice":position.map(|lot|lot.entry_price),"pointValue":self.terms.point_value,"lastMark":bar.close});
        if let Some(hash) = &owner.fee_override_hash {
            accounting["sourceFeeOverrideHash"] = json!(hash);
        }
        accounting
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn compile(
        workflow: &Value, primary_timeframe: Option<&str>, score_start: i64, run_id: Option<&'a str>, terms: Execution,
        risk_enabled: bool, feedback_enabled: bool, exit_override: Option<&Value>,
    ) -> Result<Self> {
        let config = exit_override.unwrap_or(&workflow["runtimeSpecs"]["eeSpec"]);
        if config["schemaVersion"] != "strategy-exit-lifecycle.v3" {
            return Err(invalid("single-clock lifecycle requires exit lifecycle v3"));
        }
        let rules = config["rules"].as_array().ok_or_else(|| invalid("missing single-clock exit rules"))?;
        let mut stop = None;
        let mut target = None;
        let mut break_even = None;
        let mut trailing = None;
        let mut staged = None;
        let mut exits = Vec::new();
        let mut partials = Vec::new();
        let mut reverse_rule = None;
        let mut cash_session_rule = false;
        for rule in rules {
            if rule["enabled"] == false { continue; }
            let id = field(rule, "ruleId")?.to_owned();
            let params = &rule["triggerParams"];
            let realtime = params["triggerMode"].is_null() || params["triggerMode"] == "realtime_price";
            let closes_on_primary = params["monitorTimeframe"].is_null() || params["monitorTimeframe"].as_str()
                .map(|value| value.strip_prefix("bar_").unwrap_or(value))
                == workflow["executionProfile"]["timeframe"].as_str();
            match (field(rule, "semantic")?, field(rule, "layer")?) {
                ("source_execution.next_cash_close.v1", "state") if rule["enabled"] == true && keys(params,&[]) => {
                    if cash_session_rule || rules.iter().filter(|rule|rule["enabled"] != false).count() != 1 {
                        return Err(invalid("cash session hold has competing exit rules"));
                    }
                    cash_session_rule = true;
                }
                ("hard_stop.atr_multiple", "risk") if stop.is_none() && rule["enabled"] == true
                    && params["mode"] == "atr_multiple" && realtime
                    && (params["unit"].is_null() || params["unit"] == "atr")
                    && params.as_object().is_some_and(|map| map.keys().all(|key| {
                        matches!(key.as_str(), "atrPeriod" | "mode" | "unit" | "value" | "triggerMode" | "timeframe")
                    })) => {
                    // RollingTrueRange consumes primary bars. A profile alone cannot select another clock.
                    if let Some(timeframe) = params.get("timeframe") {
                        let profile = workflow["executionProfile"].get("timeframe");
                        if primary_timeframe.is_none() || timeframe.as_str() != primary_timeframe
                            || profile.is_some_and(|value| value != timeframe)
                        {
                            return Err(invalid("historical ATR hard stop requires the primary market timeframe"));
                        }
                    }
                    let period = positive_integer(params, "atrPeriod")?;
                    if period > 10_000 {
                        return Err(invalid("single-clock ATR period exceeds retained bar limit"));
                    }
                    stop = Some((id, HardStop::Atr { multiplier: positive_number(params, "value")? }));
                }
                ("hard_stop.fixed_points", "risk") if stop.is_none() && rule["enabled"] == true
                    && params["mode"] == "fixed_points"
                    && (keys(params, &["mode", "value"])
                        || (params["unit"] == "points" && keys(params, &["mode", "unit", "value"]))) => {
                    stop = Some((id, HardStop::Fixed(positive_number(params, "value")?)));
                }
                ("hard_stop.percent", "risk") if stop.is_none() && rule["enabled"] == true
                    && params["mode"] == "percent" && params["unit"] == "percent"
                    && keys(params, &["mode", "unit", "value"]) => {
                    stop = Some((id, HardStop::Percent(positive_number(params, "value")?)));
                }
                ("hard_stop.reference_price", "risk") if stop.is_none() && rule["enabled"]==true
                    && (params["mode"].is_null() || params["mode"] == "reference_price")
                    && params.as_object().is_some_and(|map| {
                        map.keys().all(|key| matches!(key.as_str(), "mode" | "reference" | "tickSize" | "offsetTicks"))
                    }) => {
                    let name = params["reference"].as_str().filter(|name| !name.is_empty()).unwrap_or("structureExtreme");
                    let tick = optional_finite(params, "tickSize")?;
                    let offset = optional_finite(params, "offsetTicks")?;
                    if tick < 0.0 || offset < 0.0 || (offset > 0.0 && tick == 0.0) {
                        return Err(invalid("invalid reference stop offset"));
                    }
                    stop = Some((id, HardStop::Reference { name: name.to_owned(), offset: tick * offset }));
                }
                ("take_profit.rr","profit") if target.is_none() && rule["enabled"]==true
                    && params["mode"]=="risk_reward" && realtime
                    && (params["action"].is_null() || params["action"] == "exit_position")
                    && params.as_object().is_some_and(|map| map.keys().all(|key| {
                        matches!(key.as_str(), "mode" | "rr" | "action" | "triggerMode")
                    })) => {
                    target=Some((id,ProfitTarget::Rr(positive_number(params,"rr")?)));
                }
                ("take_profit.reference_price", "profit") if target.is_none() && rule["enabled"] == true
                    && params["mode"] == "reference_price"
                    && (params["orderType"].is_null() || params["orderType"] == "limit")
                    && params.as_object().is_some_and(|map| map.keys().all(|key|
                        matches!(key.as_str(), "mode" | "reference" | "orderType"))) => {
                    target = Some((id, ProfitTarget::Reference(field(params, "reference")?.to_owned())));
                }
                ("take_profit.percent","profit") if target.is_none() && rule["enabled"]==true
                    && params["mode"]=="percent"
                    && params.as_object().is_some_and(|fields| fields.keys().all(|key|matches!(key.as_str(),"mode"|"percent"|"pct"|"value"))) => {
                    let percent=["percent","pct","value"].into_iter().find_map(|key|positive_number(params,key).ok())
                        .ok_or_else(||invalid("take profit percent requires a positive rate"))?;
                    target=Some((id,ProfitTarget::Percent(percent)));
                }
                (kind @ ("take_profit.fixed_points" | "take_profit.atr_multiple"),"profit") if target.is_none() && rule["enabled"]==true
                    && matches!(params["mode"].as_str(), Some("fixed_points" | "atr_multiple"))
                    && params.as_object().is_some_and(|map| map.keys().all(|key| matches!(key.as_str(), "mode" | "value" | "valueBySide" | "atrPeriod"))) => {
                    if kind.strip_prefix("take_profit.") != params["mode"].as_str()
                        || params.get("value").is_some() == params.get("valueBySide").is_some() {
                        return Err(invalid("invalid take-profit distance contract"));
                    }
                    let (long,short)=if let Some(values)=params.get("valueBySide") {
                        if !keys(values,&["long","short"]) { return Err(invalid("take profit requires both side distances")); }
                        (positive_number(values,"long")?,positive_number(values,"short")?)
                    } else {
                        let value=positive_number(params,"value")?;
                        (value,value)
                    };
                    target=Some((id,if kind=="take_profit.fixed_points" {ProfitTarget::Points {long,short}} else {ProfitTarget::Atr {long,short}}));
                }
                ("break_even.after_rr", "profit") if break_even.is_none() && rule["enabled"]==true
                    && closes_on_primary && (realtime || params["triggerMode"] == "bar_close_confirmed")
                    && (params["unit"].is_null() || params["unit"] == "points")
                    && (params["onceOnly"].is_null() || params["onceOnly"].is_boolean())
                    && params.as_object().is_some_and(|map| map.keys().all(|key| matches!(key.as_str(),
                        "activateAtRR" | "offset" | "offsetTicks" | "unit" | "onceOnly" | "triggerMode" | "monitorTimeframe"))) => {
                    let offset = optional_finite(params, "offset")? + optional_finite(params, "offsetTicks")? * terms.tick_size;
                    break_even = Some(BreakEven { rule: id, activate: positive_number(params, "activateAtRR")?, offset });
                }
                ("trailing_stop.atr", "profit") if trailing.is_none() && rule["enabled"]==true
                    && closes_on_primary && (params["triggerMode"].is_null() || params["triggerMode"] == "bar_close_confirmed")
                    && params.as_object().is_some_and(|map| map.keys().all(|key| matches!(key.as_str(),
                        "activateAtRR" | "atrMultiple" | "riskRatio" | "atrPeriod" | "monotonic" | "triggerMode" | "monitorTimeframe")))
                    && params["monotonic"] != false => {
                    let activate = numeric(&params["activateAtRR"]).filter(|value| *value >= 0.0)
                        .ok_or_else(|| invalid("invalid trailing-stop activation RR"))?;
                    trailing = Some(Trailing { rule: id, activate, multiple: positive_number(params, "atrMultiple")?,
                        risk_ratio: positive_number(params, "riskRatio")? });
                }
                ("protection.staged", "profit") if staged.is_none() && rule["enabled"] == true => {
                    staged = Some(main_protection::Plan::compile(id, params)?);
                }
                ("trend_invalidation.close_confirmed", "state") if rule["enabled"] == true && closes_on_primary
                    && (realtime || params["triggerMode"] == "bar_close_confirmed")
                    && params.as_object().is_some_and(|map| map.keys().all(|key| matches!(key.as_str(),
                        "triggered" | "invalidated" | "trendValid" | "trend_valid" | "triggerMode" | "monitorTimeframe"))) => {
                    if params["triggered"] == true || params["invalidated"] == true
                        || params["trendValid"] == false || params["trend_valid"] == false
                    {
                        let trigger = if realtime { "realtime_price" } else { "bar_close_confirmed" };
                        let timeframe = workflow["executionProfile"]["timeframe"].as_str().map(str::to_owned);
                        exits.push((id, ConditionalExit::TrendInvalidated { trigger, timeframe }));
                    }
                }
                ("time_stop.max_holding", "risk") if rule["enabled"] == true
                    && params.as_object().is_some_and(|values| !values.is_empty()
                        && values.keys().all(|key| matches!(key.as_str(), "maxHoldingBars" | "maxHoldingSeconds"))) => {
                    let bars = params.get("maxHoldingBars").map(|_| positive_integer(params, "maxHoldingBars")).transpose()?;
                    let seconds = params.get("maxHoldingSeconds").map(|_| positive_integer(params, "maxHoldingSeconds")).transpose()?;
                    exits.push((id, ConditionalExit::MaxHolding { bars: bars.unwrap_or(u64::MAX),
                        seconds: seconds.map(i64::try_from).transpose()?.unwrap_or(i64::MAX) }));
                }
                ("time_stop.not_profitable", "risk") if rule["enabled"] == true
                    && params["onlyWhenNotProfitable"] == true && keys(params, &["maxHoldingBars", "onlyWhenNotProfitable"]) => {
                    exits.push((id, ConditionalExit::Unprofitable(positive_integer(params, "maxHoldingBars")?)));
                }
                ("time_stop.mfe_below_rr", "risk") if rule["enabled"] == true
                    && (keys(params, &["afterBars", "minMfeRR"]) || keys(params, &["minHoldingBars", "minMfeRR"])) => {
                    let key = if params.get("afterBars").is_some() { "afterBars" } else { "minHoldingBars" };
                    exits.push((id, ConditionalExit::LowExcursion { bars: positive_integer(params, key)?,
                        minimum_rr: positive_number(params, "minMfeRR")? }));
                }
                ("max_unrealized_loss.points", "risk") if rule["enabled"] == true && keys(params, &["value"]) => {
                    exits.push((id, ConditionalExit::LossPoints(positive_number(params, "value")?)));
                }
                ("profit_giveback.percent", "profit") if rule["enabled"] == true
                    && params.as_object().is_some_and(|map| map.keys().all(|key| matches!(key.as_str(),
                        "activateAtRR" | "maxGivebackPercent" | "minMfeAtrMultiple" | "minProfitAtrMultiple" | "activateAtAtrMultiple" | "atrPeriod"))) => {
                    let minimum_atr = ["minMfeAtrMultiple", "minProfitAtrMultiple", "activateAtAtrMultiple"].into_iter()
                        .find_map(|key| params.get(key).filter(|value| !value.is_null()).map(|_| positive_number(params, key)))
                        .transpose()?.unwrap_or(1.0);
                    exits.push((id, ConditionalExit::Giveback { activate_rr: optional_finite(params, "activateAtRR")?,
                        minimum_atr, retained: 1.0 - positive_number(params, "maxGivebackPercent")? / 100.0 }));
                }
                ("partial_take_profit.rr_ladder", "profit") if rule["enabled"] == true && keys(params, &["levels"]) => {
                    let levels = params["levels"].as_array().filter(|levels| !levels.is_empty())
                        .ok_or_else(|| invalid("partial take profit requires frozen RR levels"))?;
                    let mut seen = BTreeSet::new();
                    for level in levels {
                        if !keys(level, &["atRR", "closePercent"]) { return Err(invalid("unsupported partial take-profit level")); }
                        let at_rr = positive_number(level, "atRR")?;
                        let fraction = positive_number(level, "closePercent")?;
                        if fraction > 1.0 || !seen.insert(at_rr.to_bits()) { return Err(invalid("invalid partial take-profit ladder")); }
                        partials.push(PartialLevel { rule: id.clone(), trigger: PartialTrigger::Rr { at: at_rr, fraction } });
                    }
                }
                ("partial_take_profit.reference_price", "profit") if rule["enabled"] == true
                    && params["mode"] == "reference_price"
                    && (params["orderType"].is_null() || params["orderType"] == "limit")
                    && params.as_object().is_some_and(|map| map.keys().all(|key|
                        matches!(key.as_str(), "mode" | "reference" | "closeQuantity" | "orderType"))) => {
                    let name = field(params, "reference")?.to_owned();
                    let quantity = positive_number(params, "closeQuantity")?;
                    partials.push(PartialLevel { rule: id, trigger: PartialTrigger::Reference { name, quantity } });
                }
                ("reverse_signal.reduce_then_close", "state") if reverse_rule.is_none()
                    && rule["enabled"] == true
                    && (params["policy"].is_null() || matches!(params["policy"].as_str(),
                        Some("ignore" | "reduce_only" | "close_only" | "close_immediately" | "reduce_then_close")))
                    && (params["ownershipScope"].is_null() || matches!(params["ownershipScope"].as_str(), Some("any_route" | "entry_route_only")))
                    && (params["mode"].is_null() || matches!(params["mode"].as_str(),Some("close_immediately" | "reduce_then_close")))
                    && params.as_object().is_some_and(|params| params.keys().all(|key|
                        matches!(key.as_str(),"policy"|"ownershipScope"|"mode"))) => {
                    if params["policy"] != "ignore" {
                        reverse_rule = Some(ReverseRule {id, owner_only: params["ownershipScope"] == "entry_route_only",
                            reduce_only: params["policy"] == "reduce_only"});
                    }
                }
                (semantic, _) => return Err(invalid(format!("unsupported historical exit rule {id} ({semantic})"))),
            }
        }
        if terms.max_holding_bars > 0 {
            let mut id = String::from("backtest.max_holding");
            while rules.iter().any(|rule| rule["ruleId"] == id) {
                id.push_str(".task");
            }
            exits.push((id, ConditionalExit::MaxHolding { bars: terms.max_holding_bars, seconds: i64::MAX }));
        }
        if !partials.is_empty() && terms.quantity > 1.0 && terms.slice_fee_per_contract.is_none() && terms.stock_fees.is_none() {
            return Err(invalid("partial exit requires linear contract fees"));
        }
        let (risk,position_risk) = if risk_enabled { Risk::compile(&workflow["runtimeSpecs"]["riskSpec"])? }
            else { (Vec::new(),Vec::new()) };
        let pending_risk = workflow["runtimeSpecs"]["riskSpec"]["rules"].as_array().into_iter().flatten()
            .filter(|rule| risk_enabled && rule["enabled"] != false && rule["phase"] == "pending_order" && rule["subjectScope"] == "order_intent")
            .map(PendingRisk::compile).collect::<Result<Vec<_>>>()?;
        let atr_period = ["risk", "profit", "state"].into_iter().find_map(|layer| rules.iter()
                .filter(|rule| rule["layer"] == layer).find_map(|rule| rule["triggerParams"]["atrPeriod"].as_u64().filter(|period| *period > 0)))
            .unwrap_or(14);
        if atr_period > 10_000 { return Err(invalid("Studio ATR period exceeds retained bar limit")); }
        let atr_period = atr_period as usize;
        let candidate_risk_distance = workflow["runtimeSpecs"]["eeSpec"]["rules"].as_array()
            .into_iter().flatten().filter(|rule| rule["enabled"] != false).find_map(|rule| {
                let distance = positive_number(&rule["triggerParams"], "value").ok()?;
                match rule["semantic"].as_str()? {
                    "hard_stop.fixed_points" => Some(RiskDistance::Fixed(distance)),
                    "hard_stop.atr_multiple" => Some(RiskDistance::Atr(distance)),
                    _ => None,
                }
            });
        let atr = if matches!(stop,Some((_,HardStop::Atr {..}))) || matches!(target,Some((_,ProfitTarget::Atr {..})))
            || trailing.is_some() || staged.is_some()
            || exits.iter().any(|(_, rule)| matches!(rule, ConditionalExit::Giveback {..}))
            || risk.iter().any(|rule| matches!(rule, Risk::PerTrade { limit: TradeRiskLimit { distance: RiskDistance::Atr(_), .. }, .. })) {
            Some(RollingTrueRange::new(atr_period))
        } else {
            None
        };
        Ok(Self {
            exit: ExitRules { stop, target, break_even, trailing, staged, exits, partials, reverse_rule,
                decision_spec_id:None, stop_order_type:None, target_order_type:None },
            perpetual_replay: None,
            risk,
            position_risk,
            pending_risk,
            entry_price_bounds: None,
            entry_geometry: false,
            minute_matching: false,
            opening_range: None,
            opening_range_atr: None,
            opening_range_atr_value: None,
            next_open_schedule: None, daily_clock_owner: None, prepaid_source_fee: None,
            entry_budget: super::entry_budget::Ledger::default(),
            market_close: None,
            first_market_close: None,
            same_open_reentry: false,
            cash_session_rule,
            capacity: None,
            multilot: false,
            existing_quantity:0.0,existing_cost:0.0,reservations:0,
            cash_session: None,
            atr,
            atr_period, candidate_risk_distance, average_volume: None,
            counts: BTreeMap::new(),
            lot: None,
            pending_entry: None,
            pending_exit: None,
            score_start,
            closed_trades: 0,
            run_id,
            scored_bars: 0,
            terms,
            cash: terms.initial_cash,
            last_realized_loss: None,
            entry_order_times: BTreeMap::new(),
            account: run_id.is_none().then(|| Account::new(terms.initial_cash)),
            account_limits: None, latest_account_trigger: None, prop_path: None, research_equity:false, research_close:None,
            exposure_limits: HardLimits::default(),
            session_policy: None, requested_end: None, flatten_at_end: true,
            feedback: feedback_enabled.then(super::feedback::Ledger::default),
            days: BTreeMap::new(),
            identity_json: Vec::new(),
            projected_model: false,
            backtest_shadow: false,
            candidate_entry_atr: false,
            execution: None,
            report_risk: None,
        })
    }

    pub(super) fn feedback_snapshot(&mut self) -> Option<super::feedback::Snapshot> {
        self.feedback.as_mut().map(super::feedback::Ledger::begin_bar)
    }

    pub(in crate::recorded) fn bind_policy(&mut self, plan: &'a super::report::Plan) -> Result<()> {
        self.perpetual_replay = plan.perpetual_replay.as_ref();
        self.backtest_shadow = self.run_id.is_some() && !plan.request["unifiedRuntimeShadow"].is_null();
        let exit = &plan.request["exitEngine"]["compiledSpec"];
        self.exit.decision_spec_id = exit["eeSpecId"].as_str().map(str::to_owned);
        let layers = &exit["strategyEESpec"]["layers"];
        let order_type = |layer: &str, id: Option<&str>| layers[layer].as_array().into_iter().flatten()
            .find(|rule| id.is_some_and(|id| rule["ruleId"] == id))
            .and_then(|rule| rule["params"]["orderType"].as_str()).map(str::to_owned);
        self.exit.stop_order_type = order_type("risk", self.exit.stop.as_ref().map(|(id,_)|id.as_str()));
        self.exit.target_order_type = order_type("profit", self.exit.target.as_ref().map(|(id,_)|id.as_str()));
        self.report_risk = plan.risk_spec.as_ref();
        self.candidate_entry_atr = plan.request["candidateLedgerCapture"]["clockProfile"] == "RTH_1M_TO_5M_V1";
        self.flatten_at_end = plan.request["execution"]["flattenAtEnd"] != false;
        self.research_equity = plan.research_session.is_some();
        self.research_close = plan.research_session.as_ref().and_then(super::research_session::Plan::terminal_close);
        self.prop_path = (plan.request["taskTemplateId"] == prop::TEMPLATE && self.run_id.is_some())
            .then(ReplayPath::default);
        if let Some(spec) = self.report_risk {
            (self.risk, self.position_risk) = Risk::compile_effective(spec)?;
            self.pending_risk = spec["rules"]["pendingOrder"].as_array().into_iter().flatten()
                .filter(|rule| spec["enabled"] != false && rule["enabled"] != false)
                .map(PendingRisk::compile).collect::<Result<Vec<_>>>()?;
        }
        if self.atr.is_none() && self.risk.iter().any(|rule| matches!(rule,
            Risk::PerTrade { limit: TradeRiskLimit { distance: RiskDistance::Atr(_), .. }, .. })) {
            self.atr = Some(RollingTrueRange::new(self.atr_period));
        }
        self.account_limits = plan.account_rules.as_ref().map(|rules| account_risk::State::new(rules, self.cash));
        self.exposure_limits = plan.exposure_limits;
        self.session_policy = plan.session_policy.as_ref();
        self.entry_price_bounds = plan.entry_price_bounds.as_ref();
        self.entry_geometry = plan.entry_geometry;
        self.minute_matching = plan.minute_matching;
        self.opening_range = plan.opening_range.as_ref();
        self.opening_range_atr = self.opening_range.map(|policy| super::technical::PineAtr::new(policy.atr_period));
        self.same_open_reentry = plan.same_open_reentry;
        self.cash_session = plan.cash_session.as_ref();
        if let Some(spec) = &plan.entry_capacity {
            if self.cash_session.is_some() {
                return Err(invalid("cash session hold requires the same-open single-lot owner"));
            }
            self.multilot = true;
            self.capacity = Some(capacity::CapacityBook::new(spec.clone()));
        }
        if self.cash_session_rule != self.cash_session.is_some() {
            return Err(invalid("cash session hold requires matching execution and exit spec"));
        }
        self.next_open_schedule = plan.next_open_schedule.as_ref();
        self.daily_clock_owner = plan.daily_clock_owner.as_ref();
        if plan.request["execution"]["dailyExecutionClock"].is_object()
            && self.exit.exits.iter().any(|(_, rule)| matches!(rule, ConditionalExit::MaxHolding { seconds, .. } if *seconds != i64::MAX))
        {
            return Err(invalid("daily_clock_unsupported_intraday_ee_deadline_requires_execution_minutes"));
        }
        self.entry_budget = super::entry_budget::Ledger::bind(plan.entry_budget.as_ref());
        self.market_close = plan.market_close_clocks.as_ref();
        for group in ["preEntry", "position"] {
            for rule in self.report_risk.filter(|spec| spec["enabled"] != false).into_iter()
                .flat_map(|spec|spec["rules"][group].as_array().into_iter().flatten())
                .filter(|rule|rule["enabled"] != false && rule["type"] == "market_close_protection") {
                let id = field(rule,"ruleId")?;
                let policy = self.market_close.and_then(|rules|rules.get(id))
                    .ok_or_else(||invalid("missing market close protection clock"))?;
                policy.validate(plan.request["symbols"][0].as_str().ok_or_else(||invalid("missing market close symbol"))?)?;
                self.first_market_close.get_or_insert(policy);
            }
        }

        let geometry_rules_present = if self.opening_range.is_some() {
            matches!(self.exit.stop, Some((_, HardStop::Reference { offset: 0.0, .. }))) && self.exit.target.is_none()
        } else {
            matches!(self.exit.stop, Some((_, HardStop::Reference {..})))
                && matches!(self.exit.target, Some((_, ProfitTarget::Reference(_) | ProfitTarget::Rr(_))))
        };
        if self.entry_geometry && (!geometry_rules_present
            || self.exit.break_even.is_some() || self.exit.trailing.is_some() || self.exit.staged.is_some()
            || !self.exit.partials.is_empty() || self.exit.reverse_rule.is_some() || !self.exit.exits.is_empty()) {
            return Err(invalid("strategy_entry_geometry_requires_unique_reference_rules"));
        }
        if self.minute_matching && (!matches!(self.exit.target, Some((_, ProfitTarget::Rr(_))))
            || self.first_market_close.is_some() || self.perpetual_replay.is_some()) {
            return Err(invalid("minute_matching_requires_reference_stop_and_fill_based_rr"));
        }
        if self.session_policy.is_some() || self.daily_clock_owner.is_some() {
            let end = plan.request["endTime"].as_str().ok_or_else(|| invalid("missing Studio session end clock"))?;
            self.requested_end = Some(chrono::DateTime::parse_from_rfc3339(end)?.timestamp());
        }
        Ok(())
    }

    fn trade_risk(&self, limit: TradeRiskLimit, signal: &Value, price: f64) -> TradeRiskDecision {
        let atr = self.atr.as_ref().and_then(|atr| atr.value);
        let distance = match limit.distance {
            RiskDistance::Fixed(points) => Some(points),
            RiskDistance::Atr(multiple) => atr.map(|atr| atr * multiple),
            RiskDistance::ExitEngine => self.exit.stop.as_ref().and_then(|(_, stop)| match stop {
                HardStop::Fixed(points) => Some(*points),
                HardStop::Atr { multiplier } => atr.map(|atr| atr * multiplier),
                HardStop::Percent(_) => None,
                HardStop::Reference { .. } => {
                    let side = if signal["action"] == "SELL" { Side::Short } else { Side::Long };
                    stop.reference(&signal["referenceLevels"], side).map(|reference| (price - reference) * side.direction())
                }
            }),
        };
        let estimated = distance.filter(|distance| *distance > 0.0)
            .map(|distance| self.terms.quantity * distance * limit.multiplier.unwrap_or(self.terms.point_value))
            .filter(|estimated| estimated.is_finite());
        let budget = limit.session_budget.then(|| self.account_limits.as_ref().and_then(|state| state.session_loss()
            .map(|loss| (loss + self.cash - state.session_start_balance(), self.terms.stock_fees
                .map_or(self.terms.round_trip_fee, |fees|fees.round_trip(self.terms.quantity,Some(price),Some(price))))))).flatten();
        let maximum = budget.map_or(limit.maximum, |(remaining, fee)| (limit.maximum.min(remaining) - fee).max(0.0));
        TradeRiskDecision { estimated, maximum, budget, owner_missing: limit.session_budget && budget.is_none() }
    }

    fn risk_rejection(&self, bar: Bar, price: f64, signal: &Value) -> Option<&str> {
        self.risk.iter().find_map(|risk| {
            let (rule, blocked) = self.risk_result(risk, bar, price, signal, false);
            blocked.then_some(rule)
        })
    }

    fn risk_result<'r>(&self, risk: &'r Risk, bar: Bar, price: f64, signal: &Value,
                       candidate: bool) -> (&'r str, bool) {
        let day = bar.start.div_euclid(86400);
        let existing = if candidate { 0.0 } else { self.existing_quantity };
        let fills = if candidate { 0 } else { self.counts.get(&day).copied().unwrap_or(0) as usize + self.reservations };
        let (rule, blocked) = match risk {
            Risk::MarketClose { rule, position } => (rule, self.market_close
                .and_then(|rules|rules.get(rule)).and_then(|policy|policy.disposition(bar.start,
                    if *position {"position"} else {"preEntry"})).unwrap_or(true)),
            Risk::Daily { rule, maximum } => (rule, fills >= *maximum as usize),
            Risk::OpenPositions {rule,maximum} => (rule,existing != 0.0 && *maximum <= 1),
            Risk::Notional { rule, maximum } => (rule, price.abs() * self.terms.quantity > *maximum),
            Risk::PerTrade { rule, limit } => (rule, self.trade_risk(*limit, signal, price).blocked()),
            Risk::OrderQuantity {rule,maximum} => (rule,self.terms.quantity>*maximum),
            Risk::ProductPosition {rule,limit} => (rule,limit.blocked(signal["symbol"].as_str().unwrap_or_default(),self.terms.quantity)),
            Risk::SymbolPosition {rule,maximum} => (rule,existing.abs()+self.terms.quantity>*maximum),
            Risk::Window { rule, windows } => (rule, !windows.allows(bar.start)),
            Risk::EventBlackout { rule, blackout } => (rule, blackout.blocks(bar.start, signal)),
            Risk::LossCooldown {rule,seconds} => (rule, !candidate && cooldown_remaining(self.last_realized_loss,bar.start,*seconds)>0.0),
            Risk::Predicate {rule,predicate} => (rule, !predicate.evaluate(&self.entry_risk_context(signal)).allowed),
            Risk::ReferenceDistance {rule,distance,..} => (rule, !distance.evaluate(&self.entry_risk_context(signal)).allowed),
            Risk::PositionBudget {rule,budget} => (rule, !budget.evaluate(&self.entry_risk_context(signal), self.terms.point_value).allowed),
            Risk::OrderMarketGuard {rule,guard} => (rule, guard.blocked(signal)),
            Risk::SignalGuard {rule,guard} => (rule, guard.blocked(signal)),
            Risk::OrderSpacing {rule,guard,..} => (rule, guard.blocked(signal, (!candidate).then_some(&self.entry_order_times))),
        };
        (rule, blocked)
    }

    fn entry_risk_context(&self, original: &Value) -> Value {
        let mut signal = original.clone();
        if let Some(atr) = self.atr.as_ref().and_then(|atr| atr.value) {
            signal["atr"] = json!(atr);
        }
        json!({"signal":signal,"clock":{"timestamp":signal["timestamp"]},
            "lifecycle":{"lastRealizedLossAt":self.last_realized_loss.map(utc_clock)},
            "hasOpenPosition":false,"timeframe":signal["timeframe"],"tradingTimezone":"UTC"})
    }

    fn risk_decisions(&self, bar: Bar, price: f64, signal: &Value, evaluation: RiskEvaluation<'_>) -> Result<Vec<Value>> {
        let Some(spec) = self.report_risk else { return Ok(Vec::new()) };
        if spec["enabled"] == false {
            return Ok(Vec::new());
        }
        let candidate = evaluation.candidate();
        let existing = if candidate { 0.0 } else { self.existing_quantity };
        let reservations = if candidate { 0 } else { self.reservations };
        let last_loss = if candidate { None } else { self.last_realized_loss };
        let blocked_candidates: BTreeSet<&str> = if candidate {
            self.risk.iter().filter_map(|risk| {
                let (id, blocked) = self.risk_result(risk, bar, price, signal, true);
                blocked.then_some(id)
            }).collect()
        } else {
            BTreeSet::new()
        };
        let mut decisions = Vec::new();
        for scope in ["preEntry", "order", "position"] {
            for rule in spec["rules"][scope].as_array().into_iter().flatten() {
                if rule["enabled"] == false {
                    continue;
                }
                let id = field(rule, "ruleId")?;
                let kind = field(rule, "type")?;
                if matches!(kind,"max_position_age"|"max_unrealized_loss") {continue;}
                let params = &rule["params"];
                if kind == "no_overnight_positions" {
                    let symbol = field(signal, "symbol")?;
                    let result = self.session_policy.ok_or_else(|| invalid("missing frozen overnight risk evidence"))?
                        .risk_evidence(id, scope, symbol, bar.start, params)?;
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    continue;
                }
                if kind == "market_close_protection" {
                    let policy = self.market_close.and_then(|rules|rules.get(id))
                        .ok_or_else(||invalid("missing market close protection evidence"))?;
                    let result = policy.evidence(id, scope, bar.start)?;
                    let blocked = result["decision"] == "block";
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                let blocked = match evaluation {
                    RiskEvaluation::Admission(rejected_by) => rejected_by == Some(id),
                    RiskEvaluation::Candidate => blocked_candidates.contains(id),
                };
                if kind == "position_limit" {
                    let result = ProductPositionLimit::compile(params).evidence(id,scope,field(signal,"symbol")?,self.terms.quantity);
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                if kind == "event_blackout_gate" {
                    let result = EventBlackout::compile(params).evidence(id, scope, bar.start, signal);
                    if blocked != (result["decision"] == "block") {
                        return Err(invalid("Studio event blackout evidence differs from the risk decision"));
                    }
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                if scope == "order" && let Some(guard) = OrderMarketGuard::compile(kind, params) {
                    let result = guard.evidence(id, signal);
                    if blocked != (result["decision"] == "block") {
                        return Err(invalid("Studio market quality evidence differs from the order risk decision"));
                    }
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                if scope == "preEntry" && let Some(guard) = SignalGuard::compile(kind, params) {
                    let result = guard.evidence(id, kind, signal);
                    if blocked != (result["decision"] == "block") {
                        return Err(invalid("Studio signal guard evidence differs from the risk decision"));
                    }
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                if matches!(kind, "cooldown_after_order" | "duplicate_order_guard") {
                    let result = OrderSpacing::compile(params).evidence(id, kind, scope, signal,
                        (!candidate).then_some(&self.entry_order_times));
                    if blocked != (result["decision"] == "block") {
                        return Err(invalid("Studio order spacing evidence differs from the risk decision"));
                    }
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                if blocked && !matches!(kind, "daily_trade_limit" | "max_notional" | "time_window_gate" | "max_open_positions"
                    | "cooldown_after_realized_loss" | "max_order_quantity" | "max_symbol_position" | "max_risk_per_trade"
                    | "feature_predicate_gate" | "reference_stop_distance_band" | "risk_budget_position_sizing") {
                    return Err(invalid(format!("unsupported Studio account risk block evidence for {kind}")));
                }
                let mut result = json!({"ruleId":id,"type":kind,"scope":scope,"decision":if blocked {"block"} else {"allow"}});
                if matches!(kind, "feature_predicate_gate" | "reference_stop_distance_band" | "risk_budget_position_sizing") {
                    let context = self.entry_risk_context(signal);
                    let decision = match kind {
                        "feature_predicate_gate" => Predicate::compile(params)?.evaluate(&context),
                        "reference_stop_distance_band" => ReferenceDistance::compile(params).evaluate(&context),
                        _ => PositionBudget::compile(params).evaluate(&context, self.terms.point_value),
                    };
                    if blocked == decision.allowed { return Err(invalid("entry context risk snapshot diverged")); }
                    result["action"] = json!(if blocked { "BLOCK" } else { "ALLOW" });
                    result["reason"] = json!(decision.reason);
                    result["metrics"] = decision.metrics;
                    decisions.push(json!({"ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result}));
                    if blocked && !candidate { return Ok(decisions); }
                    continue;
                }
                let (reason, metrics) = match kind {
                    "daily_trade_limit" => {
                        let day = bar.start.div_euclid(86_400);
                        let fills = if candidate { 0 } else { self.counts.get(&day).copied().unwrap_or(0) };
                        let maximum = positive_number(params, "maxTradesPerDay")?;
                        if blocked {
                            if f64::from(fills) >= maximum {
                                result["reason"] = json!(format!("filled entry count {fills} reached max {maximum}"));
                            } else {
                                let reserved = reservations;
                                result["reason"] = json!(format!("entry capacity reserved: {fills} filled + {reserved} pending, max {maximum}"));
                            }
                        }
                        ("daily trade limit passed", json!({
                            "currentTradesForDay": fills,
                            "maxTradesPerDay": maximum,
                            "day": super::super::account::date(day), "reservedEntrySlots": reservations,
                            "countBasis": "CONFIRMED_ENTRY_FILLS",
                        }))
                    }
                    "time_window_gate" => {
                        let (allowed, metrics) = time_window_metrics(params, bar.start)?;
                        if allowed == blocked {
                            return Err(invalid("Studio trading window evidence differs from the rejection decision"));
                        }
                        if blocked {
                            result["reason"] = json!("signal timestamp is outside allowed trading windows");
                        }
                        ("signal timestamp is inside an allowed trading window", metrics)
                    }
                    "cooldown_after_realized_loss" => {
                        let seconds = positive_number(params,"cooldownSeconds")?;
                        let remaining = cooldown_remaining(last_loss,bar.start,seconds);
                        result["action"] = json!(if blocked {"BLOCK"}else{"ALLOW"});
                        if blocked {result["reason"]=json!("realized-loss cooldown active");}
                        ("realized-loss cooldown passed",json!({"cooldownSeconds":seconds,"remainingSeconds":remaining,
                            "lastRealizedLossAt":last_loss.map(utc_clock)}))
                    }
                    "max_notional" => {
                        let maximum = positive_number(params, "maxNotional")?;
                        let notional = price.abs() * self.terms.quantity;
                        if blocked {
                            result["reason"] = json!(format!("order notional {} exceeds max {}", risk_amount(notional), risk_amount(maximum)));
                        }
                        ("max notional passed", json!({
                            "quantity":self.terms.quantity,"entryPrice":price,"notional":notional,"maxNotional":maximum
                        }))
                    }
                    "max_risk_per_trade" => {
                        let limit = TradeRiskLimit::compile(params)?;
                        let assessed = self.trade_risk(limit, signal, price);
                        if blocked != assessed.blocked() { return Err(invalid("pre-trade risk snapshot diverged")); }
                        let mut metrics = json!({"quantity":self.terms.quantity,"estimatedRisk":assessed.estimated,"maxRiskPerTrade":assessed.maximum});
                        if assessed.owner_missing {
                            result["reason"] = json!("remaining session risk requires matching actual execution owner and fees");
                            metrics = json!({"riskBudgetScope":"remaining_session_after_fees","ownerAvailable":false});
                        } else {
                            if let Some((remaining, fee)) = assessed.budget {
                                metrics["configuredMaxRiskPerTrade"] = json!(limit.maximum);
                                metrics["remainingSessionBudget"] = json!(remaining);
                                metrics["roundTripCommission"] = json!(fee);
                            }
                            if blocked {
                                result["reason"] = json!(match assessed.estimated {
                                    Some(estimated) => format!("estimated order risk {} exceeds max {}", risk_amount(estimated), risk_amount(assessed.maximum)),
                                    None => "max risk per trade could not be evaluated: missing stop distance inputs".to_owned(),
                                });
                            }
                        }
                        ("max risk per trade passed",metrics)
                    }
                    "max_order_quantity" => {
                        let maximum=positive_number(params,"maxQuantity")?;
                        let quantity=self.terms.quantity;
                        if blocked {
                            result["reason"]=json!(format!("order quantity {} exceeds max {}",risk_amount(quantity),risk_amount(maximum)));
                        }
                        ("max order quantity passed",json!({"quantity":quantity,"maxQuantity":maximum}))
                    }
                    "max_symbol_position" => {
                        let maximum=positive_number(params,"maxSymbolPosition")?;
                        let quantity=self.terms.quantity;
                        let current = existing.abs();
                        let proposed = current + quantity;
                        if blocked {
                            result["reason"]=json!(format!("symbol position {} exceeds max {}",risk_amount(proposed),risk_amount(maximum)));
                        }
                        ("max symbol position passed",json!({"currentPosition":current,"quantity":quantity,
                            "proposedPosition":proposed,"maxSymbolPosition":maximum}))
                    }
                    "max_open_positions" => {
                        let maximum = positive_number(params,"maxOpenPositions")?;
                        if blocked { result["reason"] = json!(format!("open positions 1 reached or exceeds max {maximum}")); }
                        ("max open positions passed",json!({
                            "currentOpenPositions":usize::from(existing != 0.0),"proposedOpenPositions":1,
                            "maxOpenPositions":maximum,"currentSymbolPosition":existing,"isReducingExistingPosition":false,
                        }))
                    },
                    _ => return Err(invalid(format!("unsupported Studio account risk evidence rule {kind}"))),
                };
                if !blocked {
                    result["reason"] = json!(reason);
                }
                result["metrics"] = metrics;
                if kind == "daily_trade_limit" {
                    result["reasonCode"] = json!(if !blocked {"DAILY_ENTRY_FILL_ALLOWED"}
                        else if result["metrics"]["currentTradesForDay"].as_f64().unwrap_or_default() >= positive_number(params,"maxTradesPerDay")? {
                            "DAILY_ENTRY_FILL_LIMIT"
                        } else {"DAILY_ENTRY_CAPACITY_RESERVED"});
                }
                decisions.push(json!({
                    "ruleId":id,"ruleDigest":format!("{:x}",Sha256::digest(rule.to_string())),"result":result,
                }));
                if blocked && !candidate {
                    return Ok(decisions);
                }
            }
        }
        Ok(decisions)
    }

    fn fill(&mut self, result: &mut Events, order: EntryOrder, bar: Bar, atr: Option<f64>) -> Result<bool> {
        let atr = if self.candidate_entry_atr {
            Some(order.candidate_atr.filter(|atr| atr.is_finite() && *atr > 0.0)
                .ok_or_else(|| invalid("candidate_clock_native_atr20_missing_or_invalid"))?)
        } else { atr };
        let at_close = matches!(self.terms.fill, FillModel::BarClose);
        let model_at_close = self.projected_model && at_close;
        let (time, raw, reason) = if model_at_close {
            (bar.start, order.model_limit_price.ok_or_else(||invalid("legacy simulation order price missing"))?, None)
        } else if at_close {
            (bar.end, bar.close, None)
        } else {
            (bar.start, bar.open, Some("entry_price_touched"))
        };
        let side = order.side;
        let price = if model_at_close {raw} else {self.terms.slipped(raw, side.direction())};
        let reference = self.exit.stop.as_ref().and_then(|(_, stop)| stop.reference(&order.references, side));
        let entry_equity = self.cash + (self.existing_quantity * price - self.existing_cost) * self.terms.point_value;
        let exposure_rejection = self.exposure_limits.measures_exposure().then(|| self.exposure_limits.exposure_rejection(
            entry_equity,
            self.existing_quantity.abs() * price * self.terms.point_value,
            self.terms.quantity * price * self.terms.point_value,
        )).flatten();
        let reference_rule = match self.exit.target.as_ref() {
            Some((id, ProfitTarget::Reference(name))) => Some((id.clone(), reference_target(&order, name, self.terms.tick_size))),
            _ => None,
        };
        if (reference_rule.is_none() && reference.is_some_and(|stop| (price - stop) * side.direction() <= 0.0))
            || self.exposure_limits.rejects_short(side) || exposure_rejection.is_some()
        {
            if self.run_id.is_some() && !self.exposure_limits.rejects_short(side) && let Some(reason) = exposure_rejection {
                result.entry_rejections.push(EntryRejection { time, price, reason, sizing_side: None });
            }
            let state = if at_close { "REJECTED" } else { "FILLED" };
            result.events.push(json!(["ORDER_TERMINAL", time, state, false, reason, order.id, order.source_key]));
            if let Some(account) = &mut self.account { account.event(Step::EntryNotApplied { time, source_key: order.source_key, at_close }); }
            return Ok(false);
        }
        let initial_stop = reference.map(|stop| quantize(stop, self.terms.tick_size, side == Side::Short));
        let initial_risk = initial_stop.map(|stop| (price - stop) * side.direction())
            .or_else(|| self.exit.stop.as_ref().and_then(|(_, stop)| stop.distance(price, atr)));
        let initial_stop = initial_stop.or_else(|| initial_risk.map(|risk| quantize(price - side.direction() * risk,
            self.terms.tick_size, side == Side::Short)));
        let initial_atr = atr.filter(|atr| *atr > 0.0);
        let instant_trail = self.exit.trailing.as_ref().filter(|rule| rule.activate == 0.0).zip(initial_atr);
        let trail_stop = instant_trail.map(|(rule, atr)| quantize(price - side.direction() * atr * rule.multiple,
            self.terms.tick_size, side == Side::Short));
        let trail_selected = trail_stop.is_some_and(|stop| initial_stop.is_none_or(|initial| (stop - initial) * side.direction() > 0.0));
        let target = self.exit.target.as_ref().and_then(|(_, rule)| match rule {
            ProfitTarget::Percent(_) => None,
            _ => rule.distance(price, side, initial_risk, initial_atr).map(|distance| price + side.direction() * distance),
        });
        let target = if let Some(policy) = self.opening_range {
            let (_, target) = policy.prices(&order.references, side)
                .ok_or_else(|| invalid("opening_range_protection_missing_prefill_references"))?;
            target.map(|price| quantize(price, self.terms.tick_size, side == Side::Long))
        } else if let Some((_, target)) = reference_rule.as_ref() { *target } else {
            instant_trail.map(|(rule, atr)| price + side.direction() * atr * rule.multiple * rule.risk_ratio).or(target)
        };
        let entry_protection = reference_rule.and_then(|(id, target)| {
            if let Some((stop_id, HardStop::Reference { .. })) = self.exit.stop.as_ref() {
                let stop_failure = match initial_stop {
                    None => Some("required_reference_stop_missing"),
                    Some(stop) if (price - stop) * side.direction() <= 0.0 => Some("invalid_reference_stop"),
                    _ => None,
                };
                if let Some(reason) = stop_failure { return Some((reason, stop_id.clone())); }
            }
            reference_target_error(target, price, side).map(|reason| (reason, id))
        });
        let (initial_stop, initial_risk) = if entry_protection.as_ref().is_some_and(|(reason, _)| *reason == "invalid_reference_stop") {
            (None, None)
        } else {
            (initial_stop, initial_risk)
        };
        let stop = if trail_selected { trail_stop } else { initial_stop };
        let sized = self.terms.sizing.fill_quantity(self.terms.quantity, side, price, stop, self.terms.point_value, entry_equity)
            .and_then(|quantity| {
                if let Some(market) = self.terms.crypto_market {
                    if !market.perpetual && side == Side::Short { return Err("crypto_spot_short_unsupported"); }
                    let notional = quantity * market.multiplier * price;
                    if notional < market.minimum_notional { return Err("crypto_order_notional_below_minimum"); }
                    let fee = self.terms.stock_fees.expect("spot fee profile").side(quantity, Some(price), false);
                    let initial = self.perpetual_replay.map_or(notional, |perpetual| notional / perpetual.leverage);
                    if initial + fee > self.cash { return Err("crypto_order_insufficient_collateral"); }
                }
                if self.terms.sizing.varies_at_fill() && self.exposure_limits.measures_exposure()
                    && let Some(reason) = self.exposure_limits.exposure_rejection(
                        entry_equity, 0.0, quantity * price * self.terms.point_value)
                {
                    return Err(reason);
                }
                Ok(quantity)
            });
        let quantity = match sized {
            Ok(quantity) => quantity,
            Err(reason_code) => {
                if self.run_id.is_some() {
                    result.entry_rejections.push(EntryRejection { time, price, reason: reason_code, sizing_side: Some(side) });
                }
                let state = if at_close || self.terms.crypto_market.is_some() { "REJECTED" } else { "FILLED" };
                result.events.push(json!(["ORDER_TERMINAL", time, state, false, reason, order.id, order.source_key]));
                if let Some(account) = &mut self.account {
                    account.event(if self.terms.crypto_market.is_some() {
                        Step::EntryRejected { time, source_key: order.source_key }
                    } else { Step::EntryNotApplied { time, source_key: order.source_key, at_close } });
                }
                return Ok(false);
            }
        };
        if self.multilot && quantity != 1.0 {
            return Err(invalid("entry_capacity_requires_one_contract_sizing"));
        }
        result.filled = true;
        result.events.push(json!(["FILL", time, price, quantity, order.id, order.source_key]));
        let terminal = json!(["ORDER_TERMINAL", time, "FILLED", true, reason, order.id, order.source_key]);
        self.lot = Some(Lot {
            entry: time, entry_raw: raw, entry_price: price, quantity, initial_quantity: quantity, side,
            initial_stop, initial_risk, initial_atr, stop, target, opening_range_trail_active: false,
            watermark: price, trailing_updated_stop: trail_selected, protection: None, triggered_partials: BTreeSet::new(),
            mae: 0.0, mfe: 0.0, bars: u64::from(model_at_close), order,
            index: self.scored_bars + usize::from(at_close && !model_at_close),
            regular_hours: regular_hours(Bar { start: time, ..bar }),
            model_exit: self.projected_model.then(exit_preview::AppliedExit::default),
        });
        if let Some(execution) = &mut self.execution {
            execution.entries.push(self.lot.as_ref().expect("applied entry owns a lot").fill_receipt());
        }
        if let Some(fee) = self.prepaid_source_fee {
            self.cash -= fee;
        }
        if let Some(feedback) = &mut self.feedback {
            let order = &self.lot.as_ref().expect("applied entry owns the lot").order;
            let reference = order.feedback_reference.as_deref().expect("admitted entry owns the feedback reference");
            feedback.applied_entry(&order.id, reference);
        }
        self.entry_budget.fill(time)?;
        let (day, timezone) = self.entry_budget.fill_day(time)?;
        *self.counts.entry(day).or_default() += 1;
        if let Some(account) = &mut self.account {
            account.event(Step::Fill { time, day, timezone: timezone.to_owned(),
                source_key: self.lot.as_ref().expect("applied entry owns a lot").order.source_key.clone() });
        }
        if let Some((reason, rule)) = entry_protection {
            self.settle(result, bar, time, price, reason, Some(&rule), None)?;
        }
        result.events.push(terminal);
        Ok(true)
    }

    fn geometry_rejection(&self, order: &EntryOrder, raw: f64) -> Option<(&'static str, Value)> {
        if !self.entry_geometry { return None; }
        let trace = || json!({"priceBasis":"slipped_next_open"});
        if !order.next_open.is_some_and(|next| next.exact) {
            return Some(("strategy_entry_geometry_requires_exact_next_open", trace()));
        }
        let Some((_, stop @ HardStop::Reference { name: stop_name, .. })) = self.exit.stop.as_ref() else { unreachable!() };
        if !order.references.is_object() { return Some(("strategy_entry_geometry_missing_references", trace())); }
        if order.references[stop_name].as_f64().is_none() {
            return Some(("strategy_entry_geometry_invalid_references", trace()));
        }
        let frozen_stop = stop.reference(&order.references, order.side).expect("validated stop reference");
        if order.effective_stop.as_ref().is_some_and(|price| price.as_f64() != Some(frozen_stop)) {
            return Some(("strategy_entry_geometry_conflicting_stop_reference", trace()));
        }
        let tick = self.terms.tick_size;
        let short = order.side == Side::Short;
        let stop = quantize(frozen_stop, tick, short);
        if frozen_stop == 0.0 || stop == 0.0 { return Some(("strategy_entry_geometry_unusable_zero_stop", trace())); }
        if let Some(policy) = self.opening_range {
            let Some((range_stop, target_reference)) = policy.prices(&order.references, order.side) else {
                return Some(("strategy_entry_geometry_invalid_references", trace()));
            };
            if frozen_stop != range_stop {
                return Some(("strategy_entry_geometry_conflicting_stop_reference", trace()));
            }
            let direction = order.side.direction();
            let entry = self.terms.slipped(raw, direction);
            let prices = || json!({"priceBasis":"slipped_next_open","rawOpen":raw,"entryPrice":entry,"stopPrice":stop});
            if !entry.is_finite() || !stop.is_finite() {
                return Some(("strategy_entry_geometry_invalid_prices", trace()));
            }
            if [raw, entry].into_iter().any(|price| (price - stop) * direction <= 0.0
                                                || (price - frozen_stop) * direction <= 0.0) {
                return Some(("strategy_entry_geometry_on_or_through_stop", prices()));
            }
            if let Some(reference) = target_reference {
                let target = quantize(reference, tick, !short);
                if !target.is_finite() {
                    return Some(("strategy_entry_geometry_invalid_prices", trace()));
                }
                if [raw, entry].into_iter().any(|price| (target - price) * direction <= 0.0
                                                    || (reference - price) * direction <= 0.0) {
                    let mut prices = prices();
                    prices["targetPrice"] = json!(target);
                    return Some(("strategy_entry_geometry_on_or_through_target", prices));
                }
            }
            return None;
        }
        let Some((_, target_rule)) = self.exit.target.as_ref() else { unreachable!() };
        if let ProfitTarget::Rr(rr) = target_rule {
            let direction = order.side.direction();
            let entry = self.terms.slipped(raw, direction);
            let prices = || json!({"priceBasis":"slipped_next_open","rawOpen":raw,"entryPrice":entry,"stopPrice":stop});
            if !entry.is_finite() || !stop.is_finite() {
                return Some(("strategy_entry_geometry_invalid_prices", trace()));
            }
            // Use the same stop and slipped entry as fill(), but never treat
            // adverse slippage as rescuing an open through the frozen stop.
            if [raw, entry].into_iter().any(|price| {
                (price - frozen_stop) * direction <= 0.0 || (price - stop) * direction <= 0.0
            }) {
                return Some(("strategy_entry_geometry_on_or_through_stop", prices()));
            }
            let target = entry + (entry - stop) * *rr;
            if !target.is_finite() {
                return Some(("strategy_entry_geometry_invalid_target_rr", prices()));
            }
            let order_target = quantize(target, tick, !short);
            if !order_target.is_finite() || (order_target - entry) * direction <= 0.0 {
                return Some(("strategy_entry_geometry_invalid_target_rr", prices()));
            }
            return None;
        }
        let ProfitTarget::Reference(name) = target_rule else { unreachable!() };
        let Some(reference) = order.references[name].as_f64() else {
            return Some(("strategy_entry_geometry_invalid_references", trace()));
        };
        let target = quantize(reference, tick, short);
        let entry = raw + order.side.direction() * self.terms.slippage_ticks.ceil() * tick;
        let prices = || json!({"priceBasis":"slipped_next_open","rawOpen":raw,"entryPrice":entry,"stopPrice":stop,"targetPrice":target});
        if (entry - stop) * order.side.direction() <= 0.0 {
            Some(("strategy_entry_geometry_on_or_through_stop", prices()))
        } else if (target - entry) * order.side.direction() <= 0.0 {
            Some(("strategy_entry_geometry_on_or_through_target", prices()))
        } else {
            None
        }
    }

    pub(super) fn open_bar(&mut self, bar: Bar) -> Result<OpenBar> {
        self.open_source_bar(bar, None)
    }

    pub(super) fn open_source_bar(&mut self, bar: Bar, daily: Option<super::daily_clock::Row>) -> Result<OpenBar> {
        if let Some(atr) = &mut self.opening_range_atr {
            if bar.start.rem_euclid(60) != 0 || bar.end != bar.start + 60 {
                return Err(invalid("opening_range_protection_requires_closed_bar"));
            }
            self.opening_range_atr_value = atr.update(bar);
        }
        let previous_atr = self.atr.as_mut().and_then(|atr| {
            let previous = atr.value;
            atr.step(bar);
            previous
        });
        self.open_observed_bar(bar, daily, previous_atr)
    }

    pub(super) fn open_minute_matched_bar(&mut self, decision: Bar, minutes: &[Bar], previous_close: Option<i64>) -> Result<OpenBar> {
        if decision.start < self.score_start { return self.open_bar(decision); }
        if decision.start.rem_euclid(300) != 0 || decision.end != decision.start + 300 {
            return Err(invalid("minute_matching_invalid_5m_decision_bar"));
        }
        if !self.gate_blocked() { return self.open_bar(decision); }
        if previous_close != Some(decision.start) {
            return Err(invalid("minute_matching_next_decision_interval_missing"));
        }
        let minute_at = |time| -> Result<Bar> {
            let row = minutes.binary_search_by_key(&time, |bar| bar.start).ok()
                .map(|index| minutes[index]).ok_or_else(|| invalid(&format!("minute_matching_missing_1m_bar: {}", utc_clock(time))))?;
            if row.end != time + 60 {
                return Err(invalid("minute_matching_invalid_1m_bar"));
            }
            Ok(row)
        };
        let previous_atr = self.atr.as_mut().and_then(|atr| {
            let previous = atr.value;
            atr.step(decision);
            previous
        });
        let minute = minute_at(decision.start)?;
        let open_price = minute.open;
        let mut open = self.open_observed_bar(Bar {
            high:open_price, low:open_price, close:open_price, volume:0.0, ..minute
        }, None, previous_atr)?;
        if open.filled && let Some((account, lot)) = self.account.as_mut().zip(self.lot.as_ref()) {
            // The first real execution minute can settle the position before
            // the parent decision bar closes. Retain that minute's exposure
            // before arbitration, with the adverse mark bounded by the stop.
            let clock = Clock::new(Bar {source_flags:minute.source_flags | super::super::EXPLICIT_END, ..minute});
            let adverse = lot.adverse_price(minute);
            let price = lot.stop.map_or(adverse, |stop| if lot.side == Side::Long {
                adverse.max(stop)
            } else {
                adverse.min(stop)
            });
            let equity = lot.mark(self.cash, price, self.terms.point_value);
            account.observe_matched_fill(&clock, lot.observation(self.terms.point_value), self.cash, equity)?;
        }
        for time in (decision.start..decision.end).step_by(60) {
            if self.lot.is_none() { break; }
            self.match_minute(&mut open.events, minute_at(time)?)?;
        }
        Ok(open)
    }

    fn match_minute(&mut self, result: &mut Events, bar: Bar) -> Result<()> {
        let Some(lot) = &mut self.lot else { return Ok(()) };
        lot.observe_excursion(bar.open);
        let session_exit = self.session_liquidation(bar)?;
        if let Some((true, time, price, rule, trigger)) = session_exit {
            return self.settle_session(result, bar, time, price, rule, trigger);
        }
        let lot = self.lot.as_ref().expect("matched position");
        let quote = Bar {high:bar.open, low:bar.open, close:bar.open, ..bar};
        let hit = |candle| lot.stop.and_then(|price| protective_fill(candle, lot.side, price,self.terms.tick_size,false))
            .or_else(|| lot.target.and_then(|price| protective_fill(candle, lot.side, price,self.terms.tick_size,true)));
        let fill = hit(quote).map(|fill|(fill,bar.start)).or_else(||hit(bar).map(|fill|(fill,bar.end)));
        if let Some((fill, time)) = fill {
            self.settle(result, bar, time, fill.raw_price, fill.reason, Some(fill.reason), Some(&fill))?;
        } else if let Some((_, time, price, rule, trigger)) = session_exit {
            self.settle_session(result, bar, time, price, rule, trigger)?;
        } else if let Some(lot) = &mut self.lot {
            lot.observe_excursion(bar.close);
        }
        Ok(())
    }

    pub(super) fn open_counterfactual_bar(&mut self, bar: Bar, previous: Option<f64>, current: Option<f64>) -> Result<OpenBar> {
        if let Some(atr) = &mut self.atr {
            atr.value = current;
        }
        self.open_observed_bar(bar, None, previous)
    }

    fn open_observed_bar(&mut self, bar: Bar, daily: Option<super::daily_clock::Row>, previous_atr: Option<f64>) -> Result<OpenBar> {
        let mut result = Events {
            entry_rejections: Vec::new(),
            session_entry_cancellations: Vec::new(),
            events: Vec::new(), trades: Vec::new(), observations: None, prop_path: None, research_observation: None, days: None,
            filled: false, sources: Vec::new(),
        };
        if bar.start < self.score_start {
            return Ok(OpenBar { events: result, filled: false });
        }
        let bar = daily.map_or(bar, |clock| clock.opening_view(bar));
        let filled = if let Some(mut book) = self.capacity.take() {
            let filled = self.open_capacity_orders(&mut book,&mut result,bar,previous_atr)?;
            self.capacity = Some(book);
            filled
        } else {
            self.advance_open_orders(&mut result,bar,previous_atr)?
        };
        Ok(OpenBar { events: result, filled })
    }

    fn advance_open_orders(&mut self, result: &mut Events, bar: Bar, previous_atr: Option<f64>) -> Result<bool> {
        if let Some((true, time, price, rule, trigger)) = self.session_liquidation(bar)? {
            if let Some(lot) = &mut self.lot { lot.observe_excursion(price); }
            self.settle_session(result, bar, time, price, rule, trigger)?;
        }
        if self.opening_range.is_some() && let Some(lot) = &mut self.lot {
            lot.observe_excursion(bar.open);
            let quote = Bar { high:bar.open, low:bar.open, close:bar.open, ..bar };
            let fill = lot.stop.and_then(|stop| protective_fill(quote,lot.side,stop,self.terms.tick_size,false))
                .or_else(|| lot.target.and_then(|target| protective_fill(quote,lot.side,target,self.terms.tick_size,true)));
            if let Some(fill) = fill {
                self.settle(result, bar, bar.start, fill.raw_price, fill.reason, Some(fill.reason), Some(&fill))?;
            }
        }
        if self.pending_exit.is_none() && let Some(lot) = &mut self.lot
            && self.cash_session.and_then(|session|session.deadline(lot.entry)).is_some_and(|deadline|bar.start >= deadline) {
            lot.observe_excursion(bar.open);
            self.settle(result,bar,bar.start,bar.open,"next_cash_session_close",None,None)?;
        }
        let mut completed_exit = None;
        if let Some(exit) = self.pending_exit.take() {
            if exit.next_open.is_some_and(|next| (bar.start as f64) < next.epoch) {
                self.pending_exit = Some(exit);
            } else {
                if exit.next_open.is_some_and(|next| next.exact && bar.start as f64 > next.epoch) {
                    return Err(invalid("exact_next_bar_open_exit_unavailable"));
                }
                self.settle_quantity(result, bar, bar.start, bar.open, exit.reason, exit.rule.as_deref(), None, Some(exit.quantity))?;
                if self.lot.is_none() { completed_exit = Some(exit.source_index); }
            }
        }
        let mut filled_on_open = false;
        if let Some(order) = self.pending_entry.take() {
            if let Some(required) = order.required_exit
                && self.pending_exit.as_ref().is_some_and(|exit|exit.source_index == required) {
                self.pending_entry = Some(order);
                return Ok(false);
            }
            let pair_failed = order.required_exit.is_some() && order.required_exit != completed_exit;
            if pair_failed || self.session_policy.is_some_and(|policy| !policy.permits_pending_entry(order.source_time, bar.start))
                || self.first_market_close.and_then(|policy|policy.disposition(bar.start,"preEntry")) == Some(true) {
                let reason = if pair_failed {"paired exit did not fill"} else {"session deadline"};
                if self.run_id.is_some() { result.session_entry_cancellations.push((bar.start, reason)); }
                if let Some(account) = &mut self.account { account.event(Step::AccountCancelled { time: bar.start, source_key: order.source_key }); }
            } else if order.next_open.is_some_and(|next| (bar.start as f64) < next.epoch) {
                self.pending_entry = Some(order);
            } else if order.next_open.is_some_and(|next| next.exact && bar.start as f64 > next.epoch)
                || self.terms.crypto_market.is_some() && bar.start != order.source_time + (bar.end - bar.start) {
                result.events.push(json!(["ORDER_TERMINAL", bar.start, "EXPIRED", false,
                    "exact_next_bar_open_unavailable", order.id, order.source_key]));
                if let Some(account) = &mut self.account {
                    account.event(Step::EntryExpired { time: bar.start, source_key: order.source_key });
                }
            } else if let Some(reason) = self.pending_risk.iter().find_map(|rule| rule.cancellation(&order, bar, self.scored_bars)) {
                result.events.push(json!(["ORDER_TERMINAL", bar.start, "CANCELLED", false, reason, order.id, order.source_key]));
                if let Some(account) = &mut self.account { account.event(Step::AccountCancelled { time: bar.start, source_key: order.source_key }); }
            } else if let Some(reason) = self.entry_budget.opening_block(order.next_open,bar.start,self.reservations)? {
                result.events.push(json!(["ORDER_TERMINAL", bar.start, "REJECTED", false, reason, order.id, order.source_key]));
                if let Some(account) = &mut self.account { account.event(Step::EntryRejected { time: bar.start, source_key: order.source_key }); }
            } else if let Some((reason, geometry)) = self.geometry_rejection(&order, bar.open) {
                result.events.push(json!(["ORDER_TERMINAL", bar.start, "REJECTED", false, reason, order.id, geometry, order.source_key]));
                if let Some(account) = &mut self.account { account.event(Step::GeometryRejected { time: bar.start, source_key: order.source_key, reason, geometry }); }
            } else if self.entry_price_bounds.map_or(Ok(false), |bounds| bounds.excludes(&order, bar.open))? {
                result.events.push(json!(["ORDER_TERMINAL", bar.start, "CANCELLED", false, "strategy_entry_price_outside_reference", order.id, order.source_key]));
                if let Some(account) = &mut self.account { account.event(Step::AccountCancelled { time: bar.start, source_key: order.source_key }); }
            } else {
                filled_on_open = self.fill(result, order, bar, previous_atr)?;
            }
        }
        Ok(filled_on_open)
    }

    pub(super) fn gate_blocked(&self) -> bool {
        self.lot.is_some() || self.pending_entry.is_some() || self.pending_exit.is_some()
    }

    fn session_liquidation(&self, bar: Bar) -> Result<Option<(bool, i64, f64, &'static str, Value)>> {
        let Some((policy, lot)) = self.session_policy.zip(self.lot.as_ref()) else { return Ok(None) };
        Ok(policy.liquidation(bar, lot.entry)?.map(|exit| (exit.opening, exit.time, exit.price, exit.rule, exit.evidence())))
    }

    fn settle_session(&mut self, result: &mut Events, bar: Bar, time: i64, price: f64, rule: &str, trigger: Value) -> Result<()> {
        let time = if self.lot.as_ref().is_some_and(|lot| lot.entry >= time) { bar.end } else { time };
        if rule == super::session::RESEARCH_OVERNIGHT {
            self.settle(result,bar,time,price,"market_close_protection",Some("market_close_protection.default"),None)?;
        } else {
            self.settle(result, bar, time, price, Liquidation::REASON, Some(rule), None)?;
            result.trades.last_mut().expect("session liquidation produced a trade")["riskTrigger"] = trigger;
        }
        self.pending_exit = None;
        if let Some(order) = self.pending_entry.take() && let Some(account) = &mut self.account {
            account.event(Step::AccountCancelled { time: bar.start, source_key: order.source_key });
        }
        Ok(())
    }

    pub(super) fn position_snapshot(&self) -> PositionSnapshot {
        PositionSnapshot {
            quantity: self.lot.as_ref().map_or(0.0, |lot| lot.quantity),
            pending_entry: self.pending_entry.is_some(), pending_exit: self.pending_exit.is_some(),
        }
    }

    #[cfg(feature = "studio-script")]
    pub(super) fn script_positions(&self) -> Vec<Value> {
        if let Some(capacity) = &self.capacity { return capacity.script_positions(); }
        self.lot.iter().map(|lot| lot.script_position(false)).collect()
    }

    pub(super) fn route_position(&self) -> Option<super::routing::Position> {
        self.lot.as_ref().map(|lot| super::routing::Position {side:lot.side,owner:lot.order.route_owner.clone()})
    }

    pub(super) fn record_entry_gate(&mut self, bar: Bar, open: &mut OpenBar, run_id: &str, candidates: Vec<Signal<'_>>) -> Result<()> {
        let quantity = self.lot.as_ref().map_or(0.0, |lot| lot.quantity);
        for candidate in candidates.iter().filter(|signal| matches!(signal.action, "BUY" | "SELL")) {
            self.identity_json.clear();
            serialize_signal_key(run_id, candidate, &mut self.identity_json)?;
            let key = format!("{:x}", Sha256::digest(ascii_json(std::str::from_utf8(&self.identity_json)?).as_bytes()));
            open.events.events.push(json!(["EXECUTION_GATE", bar.start, quantity,
                self.pending_entry.is_some(), self.pending_exit.is_some(), key]));
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn account_phase(&mut self, result: &mut Events, clock: &Clock, bar: Bar, risk_bar: Bar,
                     equity: f64, after_entry: bool, post_fill: bool, referenced: bool) -> Result<()> {
        let observation = self.account_limits.as_mut().map(|limits| limits.advance(clock.day, equity, self.cash));
        let state = self.account_limits.as_ref();
        if let Some(account) = &mut self.account {
            account.observe(clock, self.lot.as_ref().map(|lot| lot.observation(self.terms.point_value)),
                self.cash, equity, post_fill, referenced, state.zip(observation.as_ref()))?;
        }
        if after_entry && let Some(path) = &mut self.prop_path {
            path.points.push(Point::bar(bar.start, equity));
        }
        let Some((limits, action)) = state.and_then(|state| state.action().map(|action| (state, action))) else {
            return Ok(());
        };
        let trigger = observation.filter(|observation| observation.new_hard_breach || observation.new_session_lock).map(|_| {
            let reason = match (action, after_entry) {
                (account_risk::Action::Halt, false) => format!("intrabar equity {equity:.2} <= trailing floor {:.2}", limits.floor().expect("active floor")),
                (account_risk::Action::Halt, true) => format!("equity {equity:.2} <= trailing floor {:.2}", limits.floor().expect("active floor")),
                (account_risk::Action::LockSession, false) => format!("trading-session loss limit triggered by intrabar equity {equity:.2}"),
                (account_risk::Action::LockSession, true) => format!("trading-session loss limit triggered at equity {equity:.2}"),
            };
            json!({"type":"account_risk","ruleId":limits.rule_id(action),"timestamp":utc_clock(bar.start),
                "sessionDate":super::super::account::date(clock.day),"equity":equity,"balance":self.cash,
                "equityFloor":limits.floor(),"hardBreach":limits.halted(),"sessionLocked":limits.session_locked(),
                "action":action.liquidation(),"reason":reason})
        });
        if let Some(trigger) = &trigger {
            self.latest_account_trigger = Some(trigger.clone());
            if let Some(path) = &mut self.prop_path {
                if !after_entry { path.points.push(Point::bar(bar.start, equity)); }
                path.transitions.push(trigger.clone());
            }
        }
        let liquidated = self.lot.is_some();
        if let Some(lot) = &self.lot {
            let threshold = match action {
                account_risk::Action::Halt => limits.floor().expect("halted account has a floor"),
                account_risk::Action::LockSession => limits.session_start_balance() - limits.session_loss().expect("locked account has a session limit"),
            };
            let level = lot.entry_price + (threshold - self.cash) / (lot.quantity * self.terms.point_value * lot.side.direction());
            let fill = protective_fill(risk_bar, lot.side, level, self.terms.tick_size, false)
                .ok_or_else(|| invalid("Account liquidation threshold has no reachable executable tick in the observed bar"))?;
            let time = if after_entry && bar.start > lot.entry { bar.start } else { bar.end };
            let rule = match action {
                account_risk::Action::Halt => "account.maximum_loss_limit",
                account_risk::Action::LockSession => "optional.daily_loss_limit",
            };
            self.settle(result, bar, time, fill.raw_price, action.liquidation(), Some(rule), Some(&fill))?;
            if after_entry && let Some(path) = &mut self.prop_path {
                path.points.push(Point::bar(bar.start, self.cash));
            }
            if let Some(trigger) = &self.latest_account_trigger {
                result.trades.last_mut().expect("account liquidation produced a trade")["riskTrigger"] = trigger.clone();
            }
        } else if after_entry && let Some(trigger) = trigger && let Some(trade) = result.trades.last_mut() {
            trade["riskTrigger"] = trigger;
        }
        if after_entry || liquidated {
            self.pending_exit = None;
            if let Some(order) = self.pending_entry.take() && let Some(account) = &mut self.account {
                account.event(Step::AccountCancelled { time: bar.start, source_key: order.source_key });
            }
        }
        Ok(())
    }

    pub(super) fn close_bar(&mut self, bar: Bar, open: OpenBar, signals: Vec<Signal<'_>>, last: bool) -> Result<Events> {
        self.close_source_bar(bar, bar.start, None, open, signals, last, WorkflowGuards::default())
    }

    #[cfg(feature = "studio-script")]
    pub(super) fn close_coded_bar(&mut self, bar: Bar, open: OpenBar, rows: Vec<Value>,
                                  symbol: &str, last: bool) -> Result<Events> {
        let mut sources = Vec::with_capacity(rows.len());
        let mut seen = std::collections::BTreeSet::new();
        for mut row in rows {
            if !row.is_object() || !seen.insert(super::super::ml_projection::canonical_json(&row)?) {
                continue;
            }
            let action = match row["action"].as_str() {
                Some("BUY") => "BUY",
                Some("SELL") => "SELL",
                Some("EXIT_LONG") => "EXIT_LONG",
                Some("EXIT_SHORT") => "EXIT_SHORT",
                _ => return Err(invalid("unsupported historical Coded Signal action")),
            };
            if row["symbol"].as_str().is_some_and(|source| source != symbol) {
                return Err(invalid("historical Coded Signal symbol differs from its market clock"));
            }
            row["timestamp"] = json!(utc_clock(bar.start).replace('T', " "));
            if matches!(action, "BUY" | "SELL") && let Some(quantity) = self.terms.sizing.signal_quantity() {
                row["quantity"] = json!(quantity);
            }
            let key = if let Some(key) = row["sourceSignalKey"].as_str().filter(|key| !key.is_empty()) {
                key.to_owned()
            } else if let Some(run_id) = self.run_id {
                rehashed_signal(run_id, &row, &mut self.identity_json)?
            } else {
                super::super::ml_projection::occurrence_key(&row)?
            };
            let metadata = &row["metadata"];
            let contract = match &metadata["nextBarOpenContract"] {
                Value::Null => crate::formula::Scalar::Null,
                Value::String(value) => crate::formula::Scalar::Text(value),
                _ => return Err(invalid("exact_next_bar_open_contract_invalid")),
            };
            let next_open = NextOpen::from_metadata(Some(contract), metadata["expectedNextBarOpenEpoch"].as_f64(), bar.start)?;
            sources.push(SourceSignal { row, key, action, symbol, timestamp: bar.start, next_open });
        }
        self.close_sources(bar, bar.start, None, open, sources, last)
    }

    pub(super) fn close_source_bar(&mut self, bar: Bar, label: i64, daily: Option<super::daily_clock::Row>,
                                   open: OpenBar, signals: Vec<Signal<'_>>, last: bool,
                                   guards: WorkflowGuards<'_, '_>) -> Result<Events> {
        if label < self.score_start {
            return Ok(open.events);
        }
        let mut sources = Vec::with_capacity(signals.len());
        for mut signal in signals {
            if matches!(signal.action,"BUY"|"SELL") {
                signal.quantity=self.terms.sizing.signal_quantity();
            }
            let retain_exit = self.next_open_schedule.is_some() || self.same_open_reentry || self.capacity.is_some()
                || signal.route_key.is_some() || daily.is_some();
            let closed_entry_clock = self.minute_matching || self.opening_range.is_some();
            let time = if closed_entry_clock { bar.end } else { label };
            let mut source = SourceSignal::new(signal, self.run_id, time, &mut self.identity_json, retain_exit)?;
            if closed_entry_clock {
                let contract = if self.minute_matching { "minute_matching" } else { "opening_range_protection" };
                if source.entry_side().is_none() || source.row["orderType"].as_str()
                    .is_some_and(|kind| !matches!(kind.to_ascii_uppercase().as_str(), "MKT" | "MARKET")) {
                    return Err(invalid(&format!("{contract}_only_supports_market_entries_and_standing_protection")));
                }
                let expected = bar.end as f64;
                if source.next_open.is_some_and(|next| !next.exact || next.epoch != expected) {
                    return Err(invalid(&format!("{contract}_next_open_conflicts_with_decision_close")));
                }
                source.row["timestamp"] = json!(utc_clock(bar.end));
                source.row["metadata"]["nextBarOpenContract"] = json!("exact_next_open.v1");
                source.row["metadata"]["expectedNextBarOpenEpoch"] = json!(expected);
                source.next_open = Some(NextOpen {epoch:expected, exact:true});
                if let Some(run_id) = self.run_id {
                    source.key = rehashed_signal(run_id, &source.row, &mut self.identity_json)?;
                }
            }
            if source.entry_side().is_some() && (guards.trend.is_some() || guards.volatility.is_some()) {
                if let Some(trend) = guards.trend {
                    source.row["preEntryRisk"] = trend.evaluate(bar, &source.row);
                    let risk = &source.row["preEntryRisk"];
                    let zero_tracker_size = source.row["replaySource"] == "workflow_engine_trendtracker"
                        && risk["decision"] == "degrade" && risk["effectiveQty"].as_f64() == Some(0.0);
                    if risk["decision"] == "block" || zero_tracker_size {
                        source.reject_workflow_entry("trend_guardrails blocked entry");
                    }
                }
                if let Some((reasons, diagnostics)) = guards.volatility && source.entry_side().is_some() {
                    source.reject_workflow_entry("volatility_range_gate blocked entry");
                    source.row["volatilityRangeGate"] = json!({"decision":"block","reasons":reasons,"diagnostics":diagnostics});
                    source.row["preEntryRisk"] = json!({"decision":"block","source":"risk.volatility_range_gate",
                        "reason":"low_volatility_compression","reasons":reasons,"diagnostics":diagnostics});
                }
                if let Some(run_id) = self.run_id {
                    source.key = rehashed_signal(run_id, &source.row, &mut self.identity_json)?;
                } else {
                    self.identity_json.clear();
                    serde_json::to_writer(&mut self.identity_json, &source.row)?;
                    self.identity_json.extend_from_slice(b":0");
                    source.key = format!("{:x}", Sha256::digest(ascii_json(std::str::from_utf8(&self.identity_json)?).as_bytes()));
                }
            }
            if let Some(clock) = daily {
                let owner = self.daily_clock_owner.ok_or_else(|| invalid("daily_clock_owner_receipt_mismatch"))?;
                source.bind_daily(clock, label, owner, self.run_id, &mut self.identity_json)?;
            }
            sources.push(source);
        }
        self.close_sources(bar, label, daily, open, sources, last)
    }

    pub(super) fn isolate_candidate(&mut self) {
        self.projected_model = true;
        self.risk.retain(|rule| matches!(rule, Risk::Daily { .. } | Risk::LossCooldown { .. }));
    }

    pub(super) fn bind_model_projection(&mut self) {
        self.projected_model = true;
        if self.atr.is_none() {
            self.atr = Some(RollingTrueRange::new(self.atr_period));
        }
    }

    pub(super) fn update_candidate_daily_risk(&self, bar: Bar, event: &mut Value) -> Result<()> {
        if !matches!(event["decision"].as_str(), Some("allow" | "degrade")) {
            return Ok(());
        }
        let day = bar.end.div_euclid(86_400);
        let fills = self.counts.get(&day).copied().unwrap_or_default();
        let reserved = self.reservations + usize::from(self.pending_entry.is_some());
        let rules = event["ruleResults"].as_array_mut().ok_or_else(||invalid("candidate risk rule evidence missing"))?;
        let mut updated = Vec::new();
        let mut blocks = Vec::new();
        for rule in rules.iter_mut().filter(|rule| rule["type"] == "daily_trade_limit") {
            let mut rule = rule.take();
            let maximum = rule["metrics"]["maxTradesPerDay"].as_f64()
                .ok_or_else(|| invalid("candidate daily risk maximum missing"))?;
            let filled_limit = f64::from(fills) >= maximum;
            let reserve_limit = f64::from(fills) + reserved as f64 >= maximum;
            let (decision, code, reason) = if filled_limit {
                ("block", "DAILY_ENTRY_FILL_LIMIT", format!("filled entry count {fills} reached max {maximum}"))
            } else if reserve_limit {
                ("block", "DAILY_ENTRY_CAPACITY_RESERVED", format!("entry capacity reserved: {fills} filled + {reserved} pending, max {maximum}"))
            } else {
                ("allow", "DAILY_ENTRY_FILL_ALLOWED", "daily trade limit passed".to_owned())
            };
            rule["decision"] = json!(decision);
            rule["reasonCode"] = json!(code);
            rule["reason"] = json!(reason);
            rule["metrics"]["currentTradesForDay"] = json!(fills);
            rule["metrics"]["reservedEntrySlots"] = json!(reserved);
            rule["metrics"]["day"] = json!(super::super::account::date(day));
            if decision == "block" {
                blocks.push(json!(reason));
            }
            updated.push(rule);
        }
        rules.retain(|rule|!rule.is_null());
        rules.extend(updated);
        if !blocks.is_empty() {
            event["decision"] = json!("block");
            event["reasons"].as_array_mut().expect("candidate risk reasons").extend(blocks);
        }
        Ok(())
    }

    pub(super) fn candidate_initial_risk(&self, signal: &Value, fill_price: f64) -> Option<f64> {
        if let Some(risk) = ["initialRiskPoints", "stopDistancePoints", "stop_distance_points", "hardStopPoints"]
            .into_iter().find_map(|field| signal[field].as_f64().filter(|risk| *risk > 0.0)) {
            return Some(risk);
        }
        if let Some(stop) = ["stopPrice", "stop_price", "stopLoss", "stop_loss"].into_iter()
            .find_map(|field| signal[field].as_f64().filter(|price| *price != 0.0)) && stop != fill_price {
            return Some((fill_price - stop).abs());
        }
        match self.candidate_risk_distance? {
            RiskDistance::Fixed(distance) => Some(distance),
            RiskDistance::Atr(multiple) => signal["atr"].as_f64().filter(|atr| *atr > 0.0).map(|atr| atr * multiple),
            RiskDistance::ExitEngine => None,
        }
    }

    pub(super) fn observe_candidate_atr(&mut self, bar: Bar) -> Option<f64> {
        if let Some(atr) = &mut self.atr { atr.step(bar); }
        self.current_atr()
    }

    pub(super) fn current_atr(&self) -> Option<f64> {
        self.atr.as_ref().and_then(|atr| atr.value)
    }

    pub(super) fn projected_risk(&self, bar: Bar, signal: &Value, request: &Value) -> Result<Value> {
        let action = field(signal, "action")?;
        let quantity = request["execution"]["defaultQuantity"].as_f64().filter(|quantity| *quantity != 0.0).unwrap_or(1.0);
        let mut enriched = signal.clone();
        let mut rules = Vec::new();
        let mut reasons = Vec::new();
        let source = if matches!(action, "EXIT_LONG" | "EXIT_SHORT") {
            if signal["targetPositionTransition"] == true {
                "strategy_spec_target_position_adapter"
            } else {
                "explicit_exit_signal"
            }
        } else if let Some(spec) = self.report_risk.filter(|spec| spec.as_object().is_some_and(|spec| !spec.is_empty())) {
            match self.candidate_risk_distance {
                Some(RiskDistance::Atr(multiple)) if enriched["atrMultiple"].is_null() => enriched["atrMultiple"] = json!(multiple),
                Some(RiskDistance::Fixed(distance)) if enriched["stopDistancePoints"].is_null() => enriched["stopDistancePoints"] = json!(distance),
                _ => {}
            }
            if spec["enabled"] == false {
                let reason = "runtimeSpecs.riskSpec is disabled.";
                reasons.push(reason.to_owned());
                rules.push(json!({"ruleId":spec["riskSpecId"].as_str().unwrap_or("risk.spec.disabled"),
                    "type":"risk_spec_enabled","decision":"block","reason":reason}));
            } else {
                let price = signal["price"].as_f64().ok_or_else(|| invalid("ml_projected_risk_price_invalid"))?;
                for mut rule in self.risk_decisions(bar, price, &enriched, RiskEvaluation::Candidate)? {
                    let rule = rule["result"].take();
                    if rule["decision"] == "block" {
                        reasons.push(field(&rule, "reason")?.to_owned());
                    }
                    rules.push(rule);
                }
            }
            "runtime_risk_spec"
        } else {
            reasons.push("workflow output did not include preEntryRisk".to_owned());
            "missing_workflow_risk_decision"
        };
        let decision = match source {
            "missing_workflow_risk_decision" => "not_evaluated",
            _ if reasons.is_empty() => "allow",
            _ => "block",
        };
        Ok(json!({"experimentId":"baseline","sourceSignalKey":signal["sourceSignalKey"],
            "timestamp":signal["timestamp"],"symbol":signal["symbol"],"side":action,"quantity":quantity,
            "decision":decision,"source":source,"reasons":reasons,"ruleResults":rules,"adjustments":{},"signal":enriched}))
    }

    pub(super) fn close_projected_bar(&mut self, bar: Bar, open: OpenBar, signals: Vec<Value>,
                                      symbol: &str, last: bool) -> Result<Events> {
        if bar.start < self.score_start {
            return Ok(open.events);
        }
        let sources = signals.into_iter().map(|signal| Self::projected_source(bar, signal, symbol))
            .collect::<Result<Vec<_>>>()?;
        self.close_sources(bar, bar.start, None, open, sources, last)
    }

    fn projected_source<'s>(bar: Bar, signal: Value, symbol: &'s str) -> Result<SourceSignal<'s>> {
        let action = match signal["action"].as_str() {
            Some("BUY") => "BUY",
            Some("SELL") => "SELL",
            Some("EXIT_LONG") => "EXIT_LONG",
            Some("EXIT_SHORT") => "EXIT_SHORT",
            _ => return Err(invalid("ml_projected_signal_action_invalid")),
        };
        if signal["symbol"] != symbol {
            return Err(invalid("ml_projected_signal_symbol_mismatch"));
        }
        let key = field(&signal, "sourceSignalKey")?.to_owned();
        Ok(SourceSignal {row:signal, key, action, symbol, timestamp:bar.start, next_open:None})
    }

    fn close_sources(&mut self, bar: Bar, label: i64, daily: Option<super::daily_clock::Row>,
                     open: OpenBar, sources: Vec<SourceSignal<'_>>, last: bool) -> Result<Events> {
        let OpenBar {events:mut result, filled:filled_on_open} = open;
        let marked_price = if let Some(perpetual) = self.perpetual_replay {
            let mark = perpetual.mark(bar.start)?;
            if let Some(lot) = self.lot.as_ref() {
                let multiplier = self.terms.point_value;
                let adverse = if lot.side == Side::Long { mark.low } else { mark.high };
                let initial = lot.quantity * multiplier * lot.entry_price / perpetual.leverage;
                let maintenance = lot.quantity * multiplier * adverse * perpetual.maintenance_rate;
                let funding = super::crypto::Settlement::amount(
                    perpetual.funding_between(lot.entry, bar.end, lot.quantity * lot.side.direction(), multiplier, true)?);
                let equity = lot.mark(initial + funding, adverse, multiplier);
                if equity <= maintenance {
                    // A trade candle and independent mark extremes cannot establish which
                    // protection or liquidation executed first within this interval.
                    return Err(invalid("perpetual intrabar maintenance breach needs finer liquidation evidence"));
                }
            }
            mark.close
        } else { bar.close };
        let at_close = matches!(self.terms.fill, FillModel::BarClose);
        for source in &sources {
            result.events.push(json!(["SIGNAL", source.timestamp, self.scored_bars, source.action, source.symbol, source.key]));
        }
        if daily.is_some_and(|clock| clock.expected.is_none()) && sources.iter().any(|source| source.entry_side().is_some()) {
            return Err(invalid("daily_clock_next_calendar_scope_missing"));
        }
        if let Some(mut book) = self.capacity.take() {
            self.close_capacity_orders(&mut book,&mut result,bar,sources,last,daily.map(|clock| (label, clock)))?;
            self.capacity = Some(book);
            return Ok(result);
        }
        let was_flat = self.lot.is_none();
        let has_entry = sources.iter().any(|source| source.entry_side().is_some());
        let protection = self.lot.as_ref().filter(|_| !self.minute_matching).and_then(|lot| {
            lot.stop.and_then(|stop| protective_fill(bar, lot.side, stop, self.terms.tick_size, false))
                .or_else(|| lot.target.and_then(|target| protective_fill(bar, lot.side, target, self.terms.tick_size, true)))
        });
        let clock = (self.account.is_some() || self.account_limits.is_some() || self.prop_path.is_some())
            .then(|| daily.map_or_else(|| Clock::new(bar), |clock| Clock::daily(bar, clock.open, bar.end)));
        if let Some(clock) = &clock {
            let equity = self.lot.as_ref().map_or(self.cash, |lot| {
                // Account risk observes the adverse path bounded by a triggered stop.
                // A profitable limit fill cannot mask the same bar's adverse extreme.
                let price = protection.as_ref().filter(|fill| fill.reason=="stop_loss")
                    .map_or(lot.adverse_price(bar), |fill| fill.raw_price);
                lot.mark(self.cash, price, self.terms.point_value)
            });
            let first_post_fill = !self.minute_matching && filled_on_open && self.lot.is_some();
            self.account_phase(&mut result, clock, bar, bar, equity, false, first_post_fill, has_entry)?;
        }
        let model_at_close = self.projected_model && at_close;
        if !model_at_close {
            self.record_held_entries(&mut result, bar, &sources);
        }
        self.advance_position_at_close(&mut result, bar, &sources, protection, at_close, daily.map(|clock| (label, clock)))?;
        let target_exit = self.lot.as_ref().is_some_and(|lot| sources.iter().any(|signal| {
            let current_target = if lot.side == Side::Long { 1 } else { -1 };
            signal.row["targetPositionTransition"] == true && signal.row["targetPosition"].as_i64()
                .is_some_and(|target| (-1..=1).contains(&target) && target != current_target)
        }));
        let mut target_reentry = false;
        if target_exit {
            // The explicit target closes the remainder at the decision bar's
            // close after EE arbitration, even under next-open entry pricing.
            target_reentry = self.pending_exit.take().is_none();
            self.settle(&mut result, bar, bar.end, bar.close,
                "strategy_spec_target_position_transition", Some("target-position-transition"), None)?;
        }
        let reentry = self.same_open_reentry && self.lot.is_some()
            && self.pending_exit.as_ref().is_some_and(|exit| exit.source_index == self.scored_bars);
        let close_reentry = model_at_close && self.lot.is_none()
            && result.trades.last().is_some_and(|trade| trade["exitReason"] == "reverse_signal");
        if was_flat || reentry || target_reentry || close_reentry {
            let entries = sources.into_iter().filter_map(|source| source.entry_side().map(|side| (source, side)));
            for (occurrence, (entry, side)) in entries.enumerate() {
                self.advance_entry_candidate(&mut result,bar,entry,side,occurrence,at_close,was_flat || close_reentry,reentry)?;
            }
        } else if model_at_close {
            self.record_held_entries(&mut result, bar, &sources);
        }
        if let Some(clock) = &clock {
            let filled_at_close = at_close && result.filled && self.lot.is_some();
            let risk_bar = if filled_at_close { Bar { open: bar.close, high: bar.close, low: bar.close, ..bar } } else { bar };
            let equity = self.lot.as_ref().map_or(self.cash, |lot| {
                lot.mark(self.cash, lot.adverse_price(risk_bar), self.terms.point_value)
            });
            self.account_phase(&mut result, clock, bar, risk_bar, equity, true, filled_at_close, false)?;
        }
        let boundary = last || self.research_close == Some(bar.end);
        if last && self.minute_matching && self.pending_entry.is_some() {
            return Err(invalid("minute_matching_next_open_unavailable_at_window_end"));
        }
        if boundary && self.pending_exit.as_ref().and_then(|exit| exit.next_open).is_some_and(|next| next.exact) {
            return Err(invalid("exact_next_bar_open_exit_unavailable"));
        }
        let mut terminal_start=None;
        if boundary && let Some(lot) = &self.lot {
            if last && self.cash_session.is_some() {
                return Err(invalid("cash_session_hold_exit_open_not_observed"));
            }
            if (last || self.flatten_at_end) && let Some(policy) = self.session_policy {
                policy.assert_complete(lot.entry, self.requested_end.unwrap_or(bar.end))?;
            }
            if self.flatten_at_end {
                terminal_start=Some(result.trades.len());
                self.settle(&mut result, bar, bar.end, bar.close, "flatten_at_end", None, None)?;
                if let Some(path) = &mut self.prop_path {
                    path.points.push(Point::bar(bar.end, self.cash));
                }
            }
        }
        let equity = if let Some(lot) = self.lot.as_ref() {
            let funding = self.perpetual_replay.map(|perpetual| {
                perpetual.funding_between(lot.entry, bar.end, lot.quantity * lot.side.direction(), self.terms.point_value, false)
            }).transpose()?.map_or(0.0, super::crypto::Settlement::amount);
            lot.mark(self.cash + funding, marked_price, self.terms.point_value)
        } else { self.cash };
        if self.research_equity {
            result.research_observation = Some(super::research_session::Observation {equity,cash:self.cash,exposed:self.lot.is_some(),terminal_start});
        }
        self.observe_equity(bar, daily, equity);
        self.scored_bars += 1;
        if last {
            if let Some(account) = &mut self.account
                && self.pending_entry.take().is_some()
            {
                // The simulation host finalizes an observed order with no following bar.
                account.event(Step::EntryEndOfWindow);
            }
            result.prop_path = self.prop_path.take();
            result.days = Some(self.observed_days()?);
            result.observations = self.account.take().map(|account| account.finish(self.scored_bars)).transpose()?;
        }
        Ok(result)
    }

    fn observe_equity(&mut self, bar: Bar, daily: Option<super::daily_clock::Row>, equity: f64) {
        let day = match daily {
            Some(clock) if clock.open < self.score_start || self.requested_end.is_some_and(|end| clock.open > end) => None,
            Some(clock) => Some(market_day(clock.opening_view(bar))),
            None => Some(market_day(bar)),
        };
        if let Some(day) = day {
            let value = self.days.entry(day).or_default();
            value.0 += 1;
            value.1 = equity;
        }
        if let Some(execution) = &mut self.execution {
            execution.observe_with_day(bar, day, equity, None, None);
        }
    }

    fn observed_days(&self) -> Result<DayEquity> {
        let observed = if self.daily_clock_owner.is_some() { self.days.values().map(|(count, _)| count).sum() }
            else { self.scored_bars };
        observed_data_days(&self.days, self.terms.initial_cash, observed)
    }

    fn record_held_entries(&mut self, result: &mut Events, bar: Bar, sources: &[SourceSignal<'_>]) {
        let time = if self.minute_matching || self.opening_range.is_some() { bar.end } else { bar.start };
        if let Some((account, lot)) = self.account.as_mut().zip(self.lot.as_ref()) {
            for (occurrence, entry) in sources.iter().filter(|source| source.entry_side().is_some()).enumerate() {
                result.sources.push((occurrence, Source {
                    key: entry.key.clone(), signal: entry.row.clone(), index: self.scored_bars,
                    order_id: String::new(), risk_decisions: Vec::new(),
                }));
                account.event(Step::Blocked {
                    time, occurrence, blocker: lot.order.source_key.clone(), after_close_fill: false,
                });
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn advance_entry_candidate(&mut self, result: &mut Events, bar: Bar, mut entry: SourceSignal<'_>, side: Side,
                               occurrence: usize, at_close: bool, was_flat: bool, reentry: bool) -> Result<()> {
        // Only the closed decision price and clock are observable at submission.
        let bar = if self.minute_matching || self.opening_range.is_some() { Bar {start:bar.end, ..bar} } else { bar };
        if let Some(session) = self.cash_session {
            if !session.admits(bar.end) {
                if was_flat && let Some(account) = &mut self.account {
                    result.sources.push((occurrence,Source {key:entry.key,signal:entry.row,index:self.scored_bars,
                        order_id:String::new(),risk_decisions:Vec::new()}));
                    account.event(Step::Unadmitted {time:bar.start,occurrence});
                }
                return Ok(());
            }
            entry.row["metadata"]["nextBarOpenContract"] = json!("exact_next_open.v1");
            entry.row["metadata"]["expectedNextBarOpenEpoch"] = json!(bar.end as f64);
            entry.next_open = Some(NextOpen {epoch:bar.end as f64,exact:true});
            if let Some(run_id) = self.run_id {
                entry.key = rehashed_signal(run_id, &entry.row, &mut self.identity_json)?;
            }
        }
        if let Some(schedule) = self.next_open_schedule
            && let Some(mut binding) = entry.bind_schedule(schedule,self.run_id,bar.start,&mut self.identity_json)? {
            binding["intent"] = json!("ENTRY");
            result.events.push(json!(["NEXT_OPEN_SCHEDULE",bar.end,binding,entry.key]));
        }
        let paired = self.pending_exit.as_ref().filter(|exit|reentry && (exit.next_open == entry.next_open
            || exit.reason == "next_cash_session_close" && exit.next_open.zip(entry.next_open)
                .is_some_and(|(close, open)|open.exact && close.epoch == open.epoch))
            && self.lot.as_ref().is_some_and(|lot|lot.quantity == exit.quantity && lot.order.symbol == entry.symbol))
            .map(|exit|exit.source_index);
        let account_allowed = self.account_limits.as_ref().is_none_or(|limits| limits.action().is_none());
        result.events.push(json!(["OPPORTUNITY", bar.end, self.lot.is_some(), self.pending_entry.is_some(),
            self.pending_exit.is_some(), account_allowed, entry.key]));
        let capacity = self.entry_budget.admission(entry.next_open,at_close.then_some(bar.end),self.reservations+usize::from(self.pending_entry.is_some()))?;
        if let Some(limit) = capacity.day {
            result.events.push(json!(["STRATEGY_ENTRY_LIMIT",bar.start,super::entry_budget::DAY_REASON,limit,entry.key]));
        }
        if let Some(limit) = capacity.session {
            result.events.push(json!(["STRATEGY_SESSION_ENTRY_LIMIT",bar.start,super::entry_budget::SESSION_REASON,limit,entry.key]));
        }
        if let Some(lot) = &self.lot && paired.is_none() {
            if was_flat && let Some(account) = &mut self.account {
                result.record_source(occurrence, Source {
                    key: entry.key, signal: entry.row, index: self.scored_bars,
                    order_id: String::new(), risk_decisions: Vec::new(),
                });
                account.event(Step::Blocked {
                    time: bar.start, occurrence, blocker: lot.order.source_key.clone(), after_close_fill: true,
                });
            }
            return Ok(());
        }
        if self.pending_entry.is_some() {
            if was_flat && let Some(account) = &mut self.account {
                result.record_source(occurrence, Source {
                    key: entry.key, signal: entry.row, index: self.scored_bars,
                    order_id: String::new(), risk_decisions: Vec::new(),
                });
                account.event(Step::PendingBlocked { time: bar.start, occurrence });
            }
            return Ok(());
        }
        if !account_allowed {
            if was_flat && let Some(account) = &mut self.account {
                result.record_source(occurrence, Source { key: entry.key, signal: entry.row,
                    index: self.scored_bars, order_id: String::new(), risk_decisions: Vec::new() });
                account.event(Step::AccountBlocked { time: bar.start, occurrence });
            }
            return Ok(());
        }
        if let Some(reason) = capacity.session.map(|_| super::entry_budget::SESSION_REASON)
            .or_else(||capacity.day.map(|_| super::entry_budget::DAY_REASON)) {
            if was_flat && let Some(account) = &mut self.account {
                result.record_source(occurrence, Source { key: entry.key, signal: entry.row,
                    index: self.scored_bars, order_id: String::new(), risk_decisions: Vec::new() });
                account.event(Step::PolicyBlocked { time: bar.start, occurrence, reason });
            }
            return Ok(());
        }
        if self.session_policy.is_some_and(|policy| {
            let allowed = if !at_close && let Some(next) = entry.next_open.filter(|next| next.exact) {
                policy.permits_pending_entry(bar.start, next.epoch as i64)
            } else {
                policy.entry_allowed(bar.start, true)
            };
            !allowed
        }) {
            if was_flat && let Some(account) = &mut self.account {
                result.record_source(occurrence, Source { key: entry.key, signal: entry.row,
                    index: self.scored_bars, order_id: String::new(), risk_decisions: Vec::new() });
                account.event(Step::PolicyBlocked { time: bar.start, occurrence, reason: "session_entry_blocked" });
            }
            return Ok(());
        }
        if self.first_market_close.and_then(|policy|policy.disposition(bar.start,"preEntry")) == Some(true) {
            if was_flat && let Some(account) = &mut self.account {
                result.record_source(occurrence, Source { key: entry.key, signal: entry.row,
                    index: self.scored_bars, order_id: String::new(), risk_decisions: Vec::new() });
                account.event(Step::PolicyBlocked { time: bar.start, occurrence, reason: "market_close_entry_blocked" });
            }
            return Ok(());
        }
        let price = entry.row["entryPrice"].as_f64().or_else(|| self.prepaid_source_fee.map(|_| bar.close))
            .ok_or_else(|| invalid("single-clock entry price missing"))?;
        match self.risk_rejection(bar, price, &entry.row) {
            Some(rule) => {
                if self.execution.is_some() {
                    let decisions = self.risk_decisions(bar, price, &entry.row, RiskEvaluation::Admission(Some(rule)))?;
                    let decision = decisions.last().ok_or_else(|| invalid("missing Studio risk rejection evidence"))?;
                    if decision["ruleId"] != rule || decision["result"]["decision"] != "block" {
                        return Err(invalid("Studio risk rejection differs from evaluated rule"));
                    }
                    result.events.push(json!(["RISK", bar.start, false, rule, decision["result"], entry.key]));
                    if let Some((_, observed)) = result.sources.iter_mut().find(|(_, source)|source.key == entry.key) {
                        observed.risk_decisions = decisions;
                    } else {
                        result.record_source(occurrence, Source { key: entry.key, signal: entry.row, index: self.scored_bars,
                            order_id: String::new(), risk_decisions: decisions });
                    }
                    if let Some(account) = &mut self.account {
                        account.event(Step::RiskBlocked { time: bar.start, occurrence, paired: paired.is_some() });
                    }
                } else {
                    result.events.push(json!(["RISK", bar.start, false, rule, entry.key]));
                }
            }
            None => {
                let captured = if self.execution.is_some() {
                    Some((entry.row.clone(), self.risk_decisions(bar, price, &entry.row, RiskEvaluation::Admission(None))?))
                } else { None };
                let paired_fill_key = if let Some(run_id) = self.run_id && paired.is_some() {
                    let exit_id = self.pending_exit.as_ref().and_then(|exit|exit.id.as_deref())
                        .ok_or_else(||invalid("same-open entry has no owning exit"))?;
                    let mut signal = entry.row.clone();
                    signal["_historicalReentryAfterExitId"] = json!(exit_id);
                    Some(rehashed_signal(run_id, &signal, &mut self.identity_json)?)
                } else { None };
                if self.risk.iter().any(|risk| matches!(risk, Risk::OrderSpacing { .. })) {
                    OrderSpacing::record(&mut self.entry_order_times, &entry.row);
                }
                let mut order = entry.order(bar.start, occurrence, self.scored_bars,
                                        self.run_id.is_none(), side, self.feedback.is_some())?;
                order.required_exit = paired;
                if let Some((signal, risk_decisions)) = captured {
                    if let Some((_, observed)) = result.sources.iter_mut().find(|(_, source)|source.key == order.source_key) {
                        observed.order_id = order.id.clone();
                        observed.risk_decisions = risk_decisions;
                    } else {
                        result.record_source(occurrence, Source {
                            key: order.source_key.clone(), signal, index: self.scored_bars,
                            order_id: order.id.clone(), risk_decisions,
                        });
                    }
                }
                result.events.push(json!(["RISK", bar.start, true, null, order.source_key]));
                let submitted=self.terms.sizing.signal_quantity().unwrap_or(1.0);
                result.events.push(json!(["ORDER", bar.start, "SUBMITTED", submitted, order.id, order.source_key]));
                if let Some(account) = &mut self.account {
                    account.event(Step::Admission { time: bar.start, occurrence, paired: paired.is_some() });
                }
                if at_close {
                    if self.pending_risk.iter().any(|rule| rule.cancellation(&order, bar, self.scored_bars).is_some()) {
                        result.events.push(json!(["ORDER_TERMINAL", bar.end, "REJECTED", false, null, order.id, order.source_key]));
                        if let Some(account) = &mut self.account { account.event(Step::EntryNotApplied { time: bar.end, source_key: order.source_key, at_close: true }); }
                    } else {
                        self.fill(result, order, bar, self.atr.as_ref().and_then(|atr| atr.value))?;
                    }
                } else {
                    if let Some(key) = paired_fill_key { order.source_key = key; }
                    self.pending_entry = Some(order);
                }
            }
        }
        Ok(())
    }

    fn advance_position_at_close(&mut self, result: &mut Events, bar: Bar, sources: &[SourceSignal<'_>],
                                 protection: Option<Protection>, at_close: bool, daily: Option<(i64, super::daily_clock::Row)>) -> Result<()> {
        let session_exit = if self.minute_matching { None } else { self.session_liquidation(bar)? };
        if let Some(lot) = self.lot.as_mut() {
            let direction = lot.side.direction();
            lot.observe_excursion(bar.close);
            if self.first_market_close.and_then(|policy|policy.disposition(bar.end,"position")) == Some(true) {
                let time = if lot.entry >= bar.start { bar.end } else { bar.start };
                self.settle(result,bar,time,bar.open,"market_close_protection",Some("market_close_protection.default"),None)?;
                self.pending_exit = None;
                if let Some(order) = self.pending_entry.take() && let Some(account) = &mut self.account {
                    account.event(Step::AccountCancelled { time: bar.start, source_key: order.source_key });
                }
            } else if let Some((_, time, price, rule, trigger)) = session_exit.filter(|(opening,_,_,rule,_)| {
                *opening || protection.is_none()
                    || (self.opening_range.is_none() && *rule == super::session::RESEARCH_OVERNIGHT)
            }) {
                self.settle_session(result, bar, time, price, rule, trigger)?;
            } else if let Some(fill) = protection {
                self.settle(result, bar, bar.end, fill.raw_price, fill.reason, Some(fill.reason), Some(&fill))?;
            } else if let Some((rule,reason)) = self.position_risk.iter().find_map(|rule|rule.exit(
                (bar.end-lot.entry) as f64, (bar.close-lot.entry_price)*lot.quantity*direction*self.terms.point_value,
            )) {
                self.settle(result,bar,bar.end,bar.close,&reason,Some(&rule),None)?;
            } else if let Some(policy) = self.opening_range {
                if lot.opening_range_trail_active
                    || (bar.close - lot.entry_price) * direction >= policy.activation_profit_points {
                    lot.opening_range_trail_active = true;
                    let previous = lot.stop.expect("opening range lot has a stop");
                    let stop = policy.ratchet(lot.side, lot.entry_price, previous,
                        bar.close, self.opening_range_atr_value, self.terms.tick_size);
                    if stop != previous {
                        lot.stop = Some(stop);
                        result.events.push(json!(["EE_DECISION",bar.end,"MOVE_STOP",
                            "opening_range_protection.atr_trail",stop,lot.order.source_key]));
                    }
                }
            } else if let Some(session) = self.cash_session {
                if self.pending_exit.is_none() && session.deadline(lot.entry) == Some(bar.end) {
                    let payload = json!({"kind":"exit","barIndex":self.scored_bars,"timestamp":utc_clock(bar.end).replace("+00:00","Z"),
                        "signal":{"reason":"next_cash_session_close","metadata":{
                            "nextBarOpenContract":"next_observed_open.v1","expectedNextBarOpenEpoch":bar.end as f64}}});
                    let digest = format!("{:x}",Sha256::digest(payload.to_string()));
                    self.pending_exit = Some(PendingExit { id:Some(format!("pending-exit-{}",&digest[..16])),
                        reason:"next_cash_session_close",rule:None, next_open:Some(NextOpen {epoch:bar.end as f64,exact:false}),
                        quantity:lot.quantity,source_index:self.scored_bars });
                }
            } else {
                lot.bars += 1;
                if let Some(model) = &mut lot.model_exit {
                    model.observe(bar);
                }
                lot.watermark = if lot.side == Side::Long { lot.watermark.max(bar.high) } else { lot.watermark.min(bar.low) };
                let atr = self.atr.as_ref().and_then(|atr| atr.value);
                let risk = self.exit.stop.as_ref().and_then(|(_, stop)| stop.distance(lot.entry_price, atr));
                let stop = if matches!(self.exit.stop, Some((_, HardStop::Reference { .. }))) { lot.initial_stop } else {
                    risk.map(|points| quantize(lot.entry_price - direction * points, self.terms.tick_size, lot.side == Side::Short))
                };
                if lot.initial_risk.is_none() {
                    lot.initial_risk = risk;
                    lot.initial_stop = stop;
                }
                let adjustment = self.exit.protection_adjustment(lot, stop, bar, atr, self.average_volume, self.terms.tick_size);
                let mut exit_binding = None;
                let (action, rule) = if let Some(decision) = self.exit.terminal(lot, bar, atr, stop, sources, adjustment.as_ref(), self.terms.tick_size) {
                    let (action, quantity) = match decision.partial {
                        Some((level, ratio)) => {
                            let quantity = lot.quantity * ratio;
                            let quantity = if let Some(spot) = self.terms.crypto_market {
                                spot.partial(lot.quantity, ratio)
                                    .ok_or_else(|| invalid("invalid crypto partial quantity grid"))?
                            } else if self.terms.stock_fees.is_some() {
                                quantity
                            } else {
                                let nearest = quantity.round();
                                if (quantity - nearest).abs() <= 1e-9 { nearest } else { quantity.floor() }
                            };
                            if (self.terms.crypto_market.is_none() || quantity > 0.0 && self.pending_exit.is_none())
                                && let Some(level) = level {
                                lot.triggered_partials.insert(level);
                            }
                            ("PARTIAL_EXIT", quantity)
                        }
                        None => ("EXIT_POSITION", lot.quantity),
                    };
                    if self.pending_exit.is_none() && quantity > 0.0 {
                        let selected = decision.signal_index.map(|index| &sources[index]);
                        if let Some(model) = &lot.model_exit {
                            let receipt = model.terminal_decision(lot, bar, &self.exit, &decision);
                            lot.model_exit.as_mut().expect("observed model exit context").decision = receipt;
                        }
                        let mut next_open = selected.and_then(|signal|signal.next_open);
                        let mut exit_id = None;
                        if !at_close && (self.next_open_schedule.is_some() || self.same_open_reentry && self.run_id.is_some() || daily.is_some()) {
                            let mut exit = selected.map_or_else(||json!({}), |signal|signal.row.clone());
                            if self.run_id.is_none() && let Some(signal) = selected {
                                exit["sourceSignalKey"] = json!(signal.key);
                                exit["barIndex"] = json!(self.scored_bars);
                            }
                            exit["symbol"] = json!(lot.order.symbol);
                            exit["action"] = json!(if lot.side == Side::Long {"SELL"} else {"BUY"});
                            exit["intent"] = json!("EXIT");
                            exit["quantity"] = json!(quantity);
                            exit["reason"] = json!(decision.reason);
                            exit["eeRuleId"] = json!(decision.rule);
                            if self.multilot {
                                exit["strategyIntentId"] = json!(format!("lot-exit:{}:{}:{}",lot.order.id,self.scored_bars,decision.rule));
                            }
                            if let Some((label, clock)) = daily {
                                let owner = self.daily_clock_owner.ok_or_else(|| invalid("daily_clock_owner_receipt_mismatch"))?;
                                if !clock.bind_signal(&mut exit, label, owner) {
                                    return Err(invalid("daily_clock_next_calendar_scope_missing"));
                                }
                                next_open = clock.expected.map(|epoch| NextOpen {epoch: epoch as f64, exact: true});
                            }
                            let binding = self.next_open_schedule.map(|schedule|schedule.bind(&mut exit, &mut next_open, bar.end))
                                .transpose()?.flatten();
                            if binding.is_some() || self.same_open_reentry && self.run_id.is_some() || daily.is_some() {
                                let payload = json!({"kind":"exit","signal":exit,"barIndex":self.scored_bars,
                                    "timestamp":utc_clock(bar.end).replace("+00:00","Z")});
                                let token = exit["strategyIntentId"].as_str().filter(|token|!token.trim().is_empty());
                                let canonical = token.map_or_else(||Cow::Owned(payload.to_string()), Cow::Borrowed);
                                let digest = format!("{:x}",Sha256::digest(canonical.as_bytes()));
                                exit_id = Some(format!("pending-exit-{}",&digest[..16]));
                            }
                            if let Some(mut binding) = binding {
                                binding["orderId"] = json!(exit_id);
                                binding["intent"] = json!("EXIT");
                                exit_binding = Some(json!(["NEXT_OPEN_SCHEDULE",bar.end,binding,null]));
                            }
                        }
                        self.pending_exit = Some(PendingExit { id: exit_id, reason: decision.reason, rule: Some(decision.rule.to_owned()),
                            next_open, quantity, source_index: self.scored_bars });
                    }
                    (action, Some(decision.rule))
                } else {
                    adjustment.map_or(("NO_ACTION", None), |adjustment| adjustment.apply(lot))
                };
                result.events.push(json!(["EE_DECISION", bar.end, action, rule, lot.order.source_key]));
                result.events.extend(exit_binding);
                if at_close && let Some(exit) = self.pending_exit.take() {
                    self.settle_quantity(result, bar, bar.end, bar.close, exit.reason, exit.rule.as_deref(), None, Some(exit.quantity))?;
                }
            }
        }
        Ok(())
    }

    fn settle(
        &mut self, output: &mut Events, bar: Bar, time: i64, raw: f64, reason: &str,
        rule: Option<&str>, protection: Option<&Protection>,
    ) -> Result<()> {
        self.settle_quantity(output, bar, time, raw, reason, rule, protection, None)
    }

    #[allow(clippy::too_many_arguments)]
    fn settle_quantity(&mut self, output: &mut Events, bar: Bar, time: i64, raw: f64, reason: &str,
                       rule: Option<&str>, protection: Option<&Protection>, quantity: Option<f64>) -> Result<()> {
        let lot = self.lot.as_mut().ok_or_else(|| invalid("single-clock settlement has no lot"))?;
        let quantity = quantity.unwrap_or(lot.quantity);
        if quantity <= 0.0 || quantity > lot.quantity { return Err(invalid("settlement exceeds the open lot quantity")); }
        let remaining = match self.terms.crypto_market {
            Some(spot) => spot.remaining(lot.quantity, quantity)
                .ok_or_else(|| invalid("crypto settlement is outside its quantity grid"))?,
            None => lot.quantity - quantity,
        };
        let immediate_protection = time == lot.entry && (self.prepaid_source_fee.is_some() && bar.start >= lot.entry
            ||
            matches!(self.exit.target, Some((_, ProfitTarget::Reference(_))))
            && matches!(reason, "required_reference_take_profit_missing" | "invalid_reference_take_profit"
                | "required_reference_stop_missing" | "invalid_reference_stop" | "reference_stop_crossed"));
        if time <= lot.entry && !immediate_protection {
            return Err(invalid("Historical position exit must be later than its entry."));
        }
        let mut price = self.terms.slipped(raw, -lot.side.direction());
        if let Some(target) = protection.filter(|fill| fill.reason=="take_profit") {
            price = if lot.side==Side::Long { price.max(target.order_price) } else { price.min(target.order_price) };
        }
        let exact = if let Some(super::stock_fee::StockFees::Notional {rate, point_value}) = self.terms.stock_fees {
            Some(super::crypto::Settlement::new(lot.entry_price, price, quantity, point_value, rate, lot.side.direction())
                .ok_or_else(|| invalid("crypto settlement amounts exceed fixed precision"))?)
        } else { None };
        let gross = exact.map_or((price - lot.entry_price) * quantity * lot.side.direction() * self.terms.point_value,
            |value| super::crypto::Settlement::amount(value.gross));
        let (entry_fee, exit_fee) = if let Some(value) = exact {
            (super::crypto::Settlement::amount(value.entry_fee), super::crypto::Settlement::amount(value.exit_fee))
        } else if let Some(fees) = self.terms.stock_fees {
            fees.settlement_fees(lot.initial_quantity, quantity, lot.entry_price, price)
        } else if let Some(fee) = self.terms.sized_contract_fee {
            fee.settlement_fees(lot.initial_quantity, quantity)
        } else if quantity == lot.initial_quantity {
            (self.terms.round_trip_fee * 0.5, self.terms.round_trip_fee * 0.5)
        } else {
            let entry_fee = (self.terms.round_trip_fee * 0.5) * quantity / lot.initial_quantity;
            let exit_fee = self.terms.slice_fee_per_contract.ok_or_else(|| invalid("partial exit requires linear contract fees"))? * quantity;
            (entry_fee, exit_fee)
        };
        let fee = entry_fee + exit_fee;
        let exact_funding = self.perpetual_replay.map(|perpetual| {
            perpetual.funding_between(lot.entry, time, quantity * lot.side.direction(), self.terms.point_value, false)
        }).transpose()?.unwrap_or_default();
        let funding = super::crypto::Settlement::amount(exact_funding);
        let net = gross - fee + funding;
        self.cash += net;
        if let Some(fee) = self.prepaid_source_fee {
            self.cash += fee;
        }
        if net < 0.0 {
            self.last_realized_loss = Some(time);
        }
        let holding_bars = if self.projected_model {
            self.scored_bars + 1 - lot.index
        } else {
            lot.bars as usize
        };
        if let Some(execution) = &mut self.execution {
            execution.exits.push(Exit {
                time, local_day: market_day(bar), settlement_day: super::super::account::market_time_day(bar, time),
                entry_time: lot.entry, entry_source: (lot.order.source_time, lot.order.source_occurrence), raw_price: raw, price,
                reason: reason.to_owned(), gross, fee, net, cash: self.cash, mae: lot.mae, mfe: lot.mfe,
                holding_bars, protection: protection.cloned(),
            });
        }
        if let Some(account) = &mut self.account {
            account.event(Step::Settlement { time });
        }
        let kind = if matches!(reason, "flatten_at_end" | "next_cash_session_close") { "EXIT" } else { "EE" };
        let mut trade = trade_row(TradeExecution {
            index: self.closed_trades, side: lot.side, entry_time: lot.entry, exit_time: time,
            quantity,
            symbol: &lot.order.symbol, point_value: self.terms.point_value, tick_size: self.terms.tick_size,
            entry_price: lot.entry_price, exit_price: price, raw_entry: lot.entry_raw, raw_exit: raw,
            slippage_ticks: self.terms.slippage_ticks, net, gross, fee, mae: lot.mae, mfe: lot.mfe, reason, rule,
            initial_stop: lot.initial_stop, initial_risk: lot.initial_risk, protection,
        });
        if let Some(exact) = exact {
            trade["quantityDecimal"] = json!(quantity.to_string());
            trade["remainingQuantityDecimal"] = json!(remaining.to_string());
            trade["quantityUnit"] = json!(if self.perpetual_replay.is_some() { "CONTRACTS" } else { "BASE" });
            trade["entryPriceDecimal"] = json!(lot.entry_price.to_string());
            trade["exitPriceDecimal"] = json!(price.to_string());
            trade["grossPnlDecimal"] = json!(super::crypto::Settlement::rendered(exact.gross));
            trade["commissionDecimal"] = json!(super::crypto::Settlement::rendered(exact.entry_fee + exact.exit_fee));
            trade["pnlDecimal"] = json!(super::crypto::Settlement::rendered(exact.gross - exact.entry_fee - exact.exit_fee + exact_funding));
            if self.perpetual_replay.is_some() {
                trade["fundingAmountDecimal"] = json!(super::crypto::Settlement::rendered(exact_funding));
            }
        }
        output.events.push(json!([kind, time, reason, rule, price, gross, fee, net, lot.order.id, trade["tradeId"], quantity, lot.order.source_key]));
        if self.run_id.is_none() || self.multilot || self.backtest_shadow {
            let mut timestamp = utc_clock(lot.order.source_time);
            if self.run_id.is_some() && self.daily_clock_owner.is_none() { timestamp = timestamp.replace("+00:00","Z"); }
            trade["entryOrder"] = json!({
                "quantity": lot.initial_quantity, "filledEntryQuantity": lot.initial_quantity, "timestamp": timestamp,
                "sourceSignalKey": lot.order.source_key, "nativeOrderId": lot.order.id,
            });
            if self.multilot { trade["entryOrder"]["nativeLotId"] = json!(lot.order.id); }
            if let Some(fee) = self.prepaid_source_fee {
                trade["entryOrder"]["sourceEntryCommissionPaid"] = json!(fee);
            }
            if matches!(self.exit.target, Some((_, ProfitTarget::Reference(_)))) {
                trade["entryOrder"]["referenceTakeProfitProtection"] = json!(true);
                if immediate_protection {
                    trade["entryOrder"]["entryProtectionExit"] = json!({"reason":reason,"ruleId":rule});
                }
            }
            if let Some(reference) = &lot.order.feedback_reference {
                trade["entryOrder"]["executionFeedbackRef"] = json!(reference);
            }
        }
        if self.backtest_shadow {
            trade["entryCommission"] = json!(entry_fee);
            trade["exitCommission"] = json!(exit_fee);
            trade["exitOrder"] = json!({});
        }
        if self.run_id.is_none() {
            if self.cash_session.is_none() && self.prepaid_source_fee.is_none() {
                trade["holdingBars"] = json!(holding_bars);
            }
            trade["experimentId"] = json!("baseline");
            trade["maePoints"] = json!(-lot.mae.abs());
            trade["mfePoints"] = json!(lot.mfe);
        }
        if self.projected_model {
            trade["entryCommission"] = json!(super::super::studio::metrics::round(entry_fee, 6));
            trade["exitCommission"] = json!(super::super::studio::metrics::round(fee - entry_fee, 6));
            if let Some(decision) = lot.model_exit.as_mut().and_then(|model| model.decision.take()) {
                if decision["action"]["reason"] == reason {
                    trade["exitEngineDecision"] = decision;
                } else if reason == "strategy_spec_target_position_transition" {
                    trade["supersededPendingExit"] = json!(true);
                }
            }
        }
        self.closed_trades += 1;
        output.trades.push(trade);
        lot.quantity = remaining;
        if lot.quantity == 0.0 { self.lot = None; }
        Ok(())
    }
}

fn keys(value: &Value, expected: &[&str]) -> bool {
    value.as_object().is_some_and(|keys| keys.len() == expected.len() && expected.iter().all(|key| keys.contains_key(*key)))
}

fn field<'a>(value: &'a Value, key: &str) -> Result<&'a str> {
    value[key].as_str().filter(|value| !value.is_empty()).ok_or_else(|| invalid(format!("missing single-clock field {key}")))
}

fn positive_integer(value: &Value, key: &str) -> Result<u64> {
    value[key].as_u64().filter(|&value| value > 0).ok_or_else(|| invalid(format!("invalid single-clock integer {key}")))
}

pub(in crate::recorded) fn numeric(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str()?.trim().parse().ok()).filter(|value| value.is_finite())
}

fn positive_number(value: &Value, key: &str) -> Result<f64> {
    numeric(&value[key]).filter(|&value| value > 0.0).ok_or_else(|| invalid(format!("invalid single-clock number {key}")))
}

fn optional_finite(value: &Value, key: &str) -> Result<f64> {
    if value[key].is_null() { return Ok(0.0); }
    numeric(&value[key]).ok_or_else(|| invalid(format!("invalid single-clock number {key}")))
}

pub(super) fn risk_amount(value: f64) -> String {
    // Match Python's six-significant-digit general format in risk evidence.
    let scientific = format!("{value:.5e}");
    let (mantissa, power) = scientific.split_once('e').expect("formatted exponent");
    let exponent = power.parse::<i32>().expect("numeric exponent");
    if !(-4..6).contains(&exponent) {
        return format!("{}e{exponent:+03}", mantissa.trim_end_matches('0').trim_end_matches('.'));
    }
    let places = (5 - exponent) as usize;
    let fixed = format!("{value:.places$}");
    if places == 0 { fixed } else { fixed.trim_end_matches('0').trim_end_matches('.').to_owned() }
}

fn parse_clock(value: &str) -> Result<NaiveTime> {
    Ok(NaiveTime::parse_from_str(value, "%H:%M")?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bar(start: i64, ny_close_second: i32, high: f64, low: f64) -> Bar {
        Bar {
            start, end: start + 300, open: high, close: high, high, low,
            ny_close_second, volume: 1.0, source_flags: 0,
        }
    }

    fn atr_stop_workflow() -> Value {
        json!({"executionProfile":{"timeframe":"5m"}, "runtimeSpecs":{"eeSpec":{
            "schemaVersion":"strategy-exit-lifecycle.v3",
            "rules":[{"ruleId":"stop", "enabled":true, "layer":"risk",
                "semantic":"hard_stop.atr_multiple",
                "triggerParams":{"atrPeriod":14, "mode":"atr_multiple", "timeframe":"5m", "value":1}}]
        }}})
    }

    #[test]
    fn atr_stop_explicit_primary_timeframe_uses_the_existing_exit_atr() {
        let mut workflow = atr_stop_workflow();
        for explicit in [true, false] {
            if !explicit {
                workflow["runtimeSpecs"]["eeSpec"]["rules"][0]["triggerParams"]
                    .as_object_mut().unwrap().remove("timeframe");
            }
            let mut ledger = Ledger::compile(&workflow, Some("5m"), 0, None,
                Execution::default(), false, false, None).unwrap();
            assert_eq!(ledger.atr_period, 14);
            assert_eq!(ledger.observe_candidate_atr(bar(0, 300, 12.0, 10.0)), None);
            let atr = ledger.observe_candidate_atr(bar(300, 600, 16.0, 15.0));
            let (_, stop) = ledger.exit.stop.unwrap();
            assert_eq!(stop.distance(16.0, atr), Some(4.0));
        }
    }

    #[test]
    fn atr_stop_refuses_missing_or_conflicting_market_clock_and_unknown_fields() {
        let mut workflow = atr_stop_workflow();
        let compile = |workflow: &Value, frame: Option<&str>| {
            Ledger::compile(workflow, frame, 0, None, Execution::default(), false, false, None)
        };
        assert!(compile(&workflow, Some("1m")).is_err());
        assert!(compile(&workflow, None).is_err());
        workflow["executionProfile"]["timeframe"] = json!("1m");
        assert!(compile(&workflow, Some("5m")).is_err());
        workflow.as_object_mut().unwrap().remove("executionProfile");
        assert!(compile(&workflow, Some("5m")).is_ok());
        for value in [json!("15m"), json!(""), json!(300), Value::Null] {
            workflow["runtimeSpecs"]["eeSpec"]["rules"][0]["triggerParams"]["timeframe"] = value;
            assert!(compile(&workflow, Some("5m")).is_err());
        }
        let mut workflow = atr_stop_workflow();
        workflow["runtimeSpecs"]["eeSpec"]["rules"][0]["triggerParams"]["other"] = json!(true);
        assert!(compile(&workflow, Some("5m")).is_err());
    }

    #[test]
    fn frozen_reference_stop_can_omit_redundant_mode() {
        let mut workflow = json!({"runtimeSpecs":{"eeSpec":{
            "schemaVersion":"strategy-exit-lifecycle.v3",
            "rules":[{"ruleId":"stop", "enabled":true, "layer":"risk",
                "semantic":"hard_stop.reference_price",
                "triggerParams":{"reference":"structureStop", "tickSize":0.25, "offsetTicks":2}}]
        }}});
        let ledger = Ledger::compile(&workflow, Some("5m"), 0, None, Execution::default(), false, false, None).unwrap();
        let (_, stop) = ledger.exit.stop.unwrap();
        assert_eq!(stop.reference(&json!({"structureStop":100.0}), Side::Long), Some(99.5));
        assert_eq!(stop.reference(&json!({"structureStop":100.0}), Side::Short), Some(100.5));
        workflow["runtimeSpecs"]["eeSpec"]["rules"][0]["triggerParams"]["mode"] = json!("fixed_points");
        assert!(Ledger::compile(&workflow, Some("5m"), 0, None, Execution::default(), false, false, None).is_err());
    }

    #[test]
    fn minute_matching_uses_real_open_fill_rr_and_intraminute_priority() {
        let workflow = json!({"runtimeSpecs":{"eeSpec":{
            "schemaVersion":"strategy-exit-lifecycle.v3",
            "rules":[
                {"ruleId":"stop","enabled":true,"layer":"risk","semantic":"hard_stop.reference_price",
                 "triggerParams":{"reference":"structureStop","tickSize":0.25,"offsetTicks":0}},
                {"ruleId":"target","enabled":true,"layer":"profit","semantic":"take_profit.rr",
                 "triggerParams":{"mode":"risk_reward","rr":2}}
            ]
        }}});
        let now = DateTime::parse_from_rfc3339("2026-01-05T14:30:00Z").unwrap().timestamp();
        let decision = bar(now, 9*3600+35*60, 102.0, 99.0);
        let coarse = Bar {start:decision.end, end:decision.end+300, open:100.0, high:112.0, low:95.0, ..decision};
        let minute = Bar {end:coarse.start+60, open:101.0, high:102.0, low:100.0, close:101.0, ..coarse};
        let second = Bar {start:minute.end,end:minute.end+60,high:108.0,..minute};
        let later_stop = Bar {start:second.end,end:second.end+60,low:97.0,..minute};
        for (bars, price, reason, time) in [
            (vec![minute,second,later_stop],107.0,"take_profit",second.end),
            (vec![minute,Bar{low:97.0,..second}],98.0,"stop_loss",second.end),
            (vec![minute,Bar{open:108.0,low:97.0,..second}],108.0,"take_profit",second.start),
        ] {
            let execution = Execution { initial_cash:10_000.0, quantity:1.0, point_value:2.0, tick_size:0.25, slippage_ticks:0.0,
                sizing:super::super::sizing::Sizing::Fixed(1.0), fill:FillModel::NextOpen, ..Execution::default() };
            let mut ledger = Ledger::compile(&workflow, Some("5m"), now, None,
                execution, false, false, None).unwrap();
            ledger.minute_matching = true;
            ledger.entry_geometry = true;
            ledger.flatten_at_end = false;
            ledger.account = Some(Account::new(execution.initial_cash));
            ledger.execution = Some(ReportExecution::new(execution.initial_cash));
            let open = ledger.open_minute_matched_bar(decision, &bars, None).unwrap();
            let entry = SourceSignal {
                row:json!({"action":"BUY","symbol":"MNQ","quantity":1,"entryPrice":decision.close,"referenceLevels":{"structureStop":98.0},
                    "timestamp":utc_clock(decision.end),"metadata":{"nextBarOpenContract":"exact_next_open.v1",
                    "expectedNextBarOpenEpoch":decision.end as f64}}),
                key:"source".into(), action:"BUY", symbol:"MNQ", timestamp:decision.end,
                next_open:Some(NextOpen{epoch:decision.end as f64, exact:true}),
            };
            assert!(ledger.close_sources(decision, decision.start, None, open, vec![entry], false).unwrap().trades.is_empty());
            assert!(ledger.pending_entry.is_some());
            let open = ledger.open_minute_matched_bar(coarse, &bars, Some(decision.end)).unwrap();
            let result = ledger.close_sources(coarse, coarse.start, None, open, vec![], true).unwrap();
            assert_eq!(result.trades.len(),1);
            let trade = &result.trades[0];
            assert_eq!(trade["entryPrice"],101.0);
            assert_eq!(DateTime::parse_from_rfc3339(trade["entryTime"].as_str().unwrap()).unwrap().timestamp(), minute.start);
            assert_eq!(trade["exitPrice"],price);
            assert_eq!(trade["exitReason"],reason);
            assert_eq!(DateTime::parse_from_rfc3339(trade["exitTime"].as_str().unwrap()).unwrap().timestamp(), time);
            let receipt = result.observations.unwrap();
            assert_eq!(receipt.advance_count, 5);
            let first_exposure = receipt.steps.iter().position(|(_, step)| {
                matches!(step, Step::Advance {row} if row["phase"] == "post_fill_account_observation"
                    && row["eventTime"] == utc_clock(minute.end).replace('T', " "))
            }).unwrap();
            let settlement = receipt.steps.iter().position(|(_, step)| matches!(step, Step::Settlement {..})).unwrap();
            assert!(first_exposure < settlement);
        }
    }

    #[test]
    fn opening_range_retains_the_old_stop_until_the_activation_bar_has_closed() {
        let workflow = json!({"runtimeSpecs":{"eeSpec":{
            "schemaVersion":"strategy-exit-lifecycle.v3",
            "rules":[{"ruleId":"stop","enabled":true,"layer":"risk","semantic":"hard_stop.reference_price",
                      "triggerParams":{"reference":"structureStop","offsetTicks":0}}]
        }}});
        let policy = super::super::opening_range::Protection::compile(&json!({
            "highReference":"rangeHigh","lowReference":"rangeLow","targetBelowRangePoints":200,
            "targetRangeMultiple":0.75,"activationProfitPoints":20,"atrPeriod":14,"atrMultiple":3.5
        })).unwrap().unwrap();
        let now = DateTime::parse_from_rfc3339("2026-01-05T14:30:00Z").unwrap().timestamp();
        for side in [Side::Long, Side::Short] {
            let reflect = |price| if side == Side::Long { price } else { 1000.0 - price };
            let candle = |index: i64, open, high, low, close| {
                let (high, low) = if side == Side::Long { (high,low) } else { (low,high) };
                let start = now + index * 60;
                Bar {start,end:start+60,open:reflect(open),high:reflect(high),low:reflect(low),close:reflect(close),
                     ny_close_second:9*3600+31*60,volume:100.0,source_flags:0}
            };
            for wide in [false, true] {
                let execution = Execution { initial_cash:100_000.,quantity:1.,point_value:2.,tick_size:0.25,
                    slippage_ticks:1.,sizing:super::super::sizing::Sizing::Fixed(1.),
                    fill:FillModel::NextOpen,..Execution::default() };
                let mut ledger = Ledger::compile(&workflow, Some("1m"),now,None,execution,false,false,None).unwrap();
                ledger.entry_geometry = true;
                ledger.opening_range = Some(&policy);
                ledger.opening_range_atr = Some(super::super::technical::PineAtr::new(policy.atr_period));
                for i in -20..0 {
                    ledger.open_bar(candle(i,500.,501.,499.,500.)).unwrap();
                }
                let decision = candle(0,500.,501.,499.,500.);
                let outer = reflect(480.);
                let stop = reflect(if wide { 280. } else { 380. });
                let source = SourceSignal { row:json!({"action":side.action(),"symbol":"MNQ","entryPrice":reflect(488.),
                    "timestamp":utc_clock(decision.end),"referenceLevels":{"rangeHigh":outer.max(stop),
                        "rangeLow":outer.min(stop),"structureStop":stop}}),
                    key:"orb-signal".into(),action:side.action(),symbol:"MNQ",timestamp:decision.end,
                    next_open:Some(NextOpen {epoch:decision.end as f64,exact:true}) };
                let open = ledger.open_bar(decision).unwrap();
                ledger.close_sources(decision,decision.start,None,open,vec![source],false).unwrap();
                for (bar, should_activate) in [
                    (candle(1,500.,501.,499.,500.),false),
                    (candle(2,500.,522.,498.,520.0),false),
                    (candle(3,519.,535.,498.,520.25),true),
                ] {
                    let open = ledger.open_bar(bar).unwrap();
                    let events = ledger.close_sources(bar,bar.start,None,open,vec![],false).unwrap();
                    assert!(events.trades.is_empty());
                    let lot = ledger.lot.as_ref().unwrap();
                    assert_eq!(lot.entry_price,reflect(500.25));
                    assert_eq!(lot.target,if wide {None} else {Some(reflect(555.))});
                    assert_eq!(lot.opening_range_trail_active,should_activate);
                    assert_eq!(lot.stop,Some(if should_activate {reflect(500.25)} else {stop}));
                }
                let bar = if wide { candle(4,522.,634.,521.,595.) } else { candle(4,522.,557.,521.,539.) };
                let open = ledger.open_bar(bar).unwrap();
                let result = ledger.close_sources(bar,bar.start,None,open,vec![],false).unwrap();
                if wide {
                    assert!(result.trades.is_empty());
                    let bar = candle(5,510.,511.,505.,509.);
                    let open = ledger.open_bar(bar).unwrap();
                    let result = ledger.close_sources(bar,bar.start,None,open,vec![],true).unwrap();
                    assert_eq!(result.trades[0]["exitReason"],"stop_loss");
                    assert_eq!(result.trades[0]["exitPrice"],reflect(509.75));
                    assert_eq!(DateTime::parse_from_rfc3339(result.trades[0]["exitTime"].as_str().unwrap()).unwrap().timestamp(),bar.start);
                } else {
                    assert_eq!(result.trades[0]["exitReason"],"take_profit");
                    assert_eq!(result.trades[0]["exitPrice"],reflect(555.));
                }
            }
        }
    }

    #[test]
    fn exit_atr_uses_partial_rolling_windows_and_ignores_the_reopening_gap() {
        let mut rolling = RollingTrueRange {
            period: 2, sums: VecDeque::from([0.0]), previous: None, running: 0.0, value: None,
        };
        for (bar, expected) in [
            (bar(0, 300, 12.0, 10.0), None),
            (bar(300, 600, 16.0, 15.0), Some(4.0)),
            (bar(1200, 1500, 22.0, 20.0), Some(3.0)),
            (bar(1500, 1800, 25.0, 23.0), Some(2.5)),
        ] {
            rolling.step(bar);
            assert_eq!(rolling.value, expected);
        }
    }

    #[test]
    fn risk_window_selects_the_dst_bound_and_includes_the_endpoint() {
        let window = json!({"windowId":"custom.1","startUtcStandard":"15:10","endUtcStandard":"16:05",
            "startUtcDaylight":"14:10","endUtcDaylight":"15:05"});
        let windows = TradingWindows::compile("America/Chicago", &[window]).unwrap();
        let at = |value: &str| DateTime::parse_from_rfc3339(value).unwrap().timestamp();
        assert!(windows.allows(at("2026-01-02T16:05:59Z")));
        assert!(windows.allows(at("2026-06-01T15:05:59Z")));
        assert!(!windows.allows(at("2026-06-01T15:06:00Z")));
    }
}
