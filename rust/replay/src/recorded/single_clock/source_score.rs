use std::collections::BTreeMap;

use chrono::DateTime;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

use super::{Bar, source_certified, source_observed, source_pine::{Contract, Position}};
use super::super::account::{date, market_day, utc_clock};

pub(super) struct Plan {
    pub(super) start: i64,
    pub(super) end: i64,
    authorized_end: i64,
    origin: i64,
    hash: String,
    fee: f64,
    stop_on_exhaustion: bool,
    calendar: Option<Calendar>,
}

enum Calendar {
    Observed(source_observed::Calendar),
    Certified(source_certified::Calendar),
}

impl Calendar {
    fn observe(&mut self, bar: Bar, equity: f64) -> Result<()> {
        match self {Self::Observed(calendar)=>calendar.observe(bar,equity), Self::Certified(calendar)=>calendar.observe(bar,equity)}
    }

    fn assert_gap(&self, start: i64, end: i64) -> Result<()> {
        match self {Self::Observed(calendar)=>calendar.assert_gap(start,end), Self::Certified(calendar)=>calendar.assert_gap(start,end)}
    }

    fn finish(self) -> Result<Value> {
        match self {Self::Observed(calendar)=>calendar.finish(), Self::Certified(calendar)=>calendar.finish()}
    }

    fn validate_terminal(&self) -> Result<()> {
        match self {
            Self::Observed(_) => Ok(()),
            Self::Certified(calendar) => calendar.validate_terminal(),
        }
    }
}

pub(super) fn clock(value: &Value) -> Result<i64> {
    let clock = DateTime::parse_from_rfc3339(value.as_str().ok_or_else(||invalid("source_scoring_aware_clock_required"))?)?;
    if clock.timestamp_subsec_nanos() != 0 { return Err(invalid("source scoring requires whole seconds")); }
    Ok(clock.timestamp())
}

impl Plan {
    pub(super) fn compile(request: &Value, contract: &Contract, certified_hash: Option<&str>) -> Result<Option<Self>> {
        let execution = &request["execution"];
        let raw = &execution["sourceScoringContract"];
        let selection = &execution["sourceSelectionBinding"];
        if !selection.is_null() && (raw.is_null() || selection["schemaVersion"] != "source-selection-binding.v1"
            || !matches!(selection["stage"].as_str(), Some("R03" | "R05"))) {
            return Err(invalid("source_selection_binding_invalid"));
        }
        if raw.is_null() { return Ok(None); }
        if raw["schemaVersion"] != "source-prefix-scoring.v1" || raw["scope"] != "DEVELOPMENT"
            || raw["accountingBasis"] != "ACTUAL_OPEN_MTM_TO_ACTUAL_CLOSE_MTM"
            || raw["historyBindingHash"] != contract.history_binding_hash
            || raw["sourceFeeOverrideHash"].as_str() != contract.fee_override_hash.as_deref()
        {
            return Err(invalid("source_scoring_history_identity_mismatch"));
        }
        let (start, end) = (clock(&raw["scoreStart"])?, clock(&raw["scoreEndExclusive"])?);
        let authorized_start = clock(&raw["authorizedReadStart"])?;
        let authorized_end = clock(&raw["authorizedReadEndExclusive"])?;
        let origin = clock(&raw["historyOrigin"])?;
        if !(authorized_start <= start && start < end && end <= authorized_end)
            || clock(&request["endTime"])? > end || origin != contract.origin
        {
            return Err(invalid("source_scoring_outside_authorized_read"));
        }
        let hash = format!("{:x}",Sha256::digest(raw.to_string()));
        let calendar_packet = &execution["sourceScoreCalendar"];
        let calendar = if let Some(bound) = raw["sourceCalendarHash"].as_str() {
            let symbol = request["symbols"][0].as_str().expect("validated source symbol");
            let timeframe = request["timeframe"].as_str().ok_or_else(||invalid("source score requires a timeframe"))?;
            let dataset = format!("{symbol}|{timeframe}");
            if calendar_packet["datasetKey"] != dataset { return Err(invalid("source_calendar_dataset_mismatch")); }
            Some(match calendar_packet["schemaVersion"].as_str() {
                Some("source-score-calendar.v2") => Calendar::Observed(source_observed::Calendar::compile(
                    calendar_packet,bound,&hash,(start,end),(authorized_start,authorized_end),&dataset)?),
                Some("source-score-calendar.v1") if certified_hash == Some(bound) => Calendar::Certified(
                        source_certified::Calendar::compile(calendar_packet,bound,&hash,(start,end),origin,timeframe)?),
                _ => return Err(invalid("source_calendar_binding_mismatch")),
            })
        } else {
            if !calendar_packet.is_null() { return Err(invalid("source_scoring_calendar_without_binding")); }
            None
        };
        Ok(Some(Self { start, end, authorized_end, origin, hash, fee:contract.fee_per_side, calendar,
            stop_on_exhaustion: selection.is_null() }))
    }
}

struct Day {
    start_equity: f64,
    equity: f64,
    observed: usize,
    last_close: i64,
    drawdown: f64,
}

#[derive(Clone, Copy)]
struct Carry {
    position: Position,
    pnl: f64,
}

#[derive(Clone, Copy)]
struct Mark {
    closed: i64,
    cash: f64,
    equity: f64,
    price: f64,
}

pub(super) struct Ledger {
    plan: Plan,
    baseline: Option<Value>,
    ending: Option<(i64, f64, f64)>,
    peak: f64,
    max_drawdown: f64,
    max_drawdown_pct: f64,
    carry: Option<Carry>,
    trades: Vec<Value>,
    days: BTreeMap<i64, Day>,
    last_close: Option<i64>,
    last_mark: Option<Mark>,
    exhausted: bool,
    entry_suppressed: bool,
    bars: usize,
    signals: usize,
    orders: usize,
    fee_cents: u64,
}

impl Ledger {
    pub(super) fn new(plan: Plan) -> Self {
        Self {plan, baseline:None, ending:None, peak:0.0, max_drawdown:0.0, max_drawdown_pct:0.0,
            carry:None, trades:Vec::new(), days:BTreeMap::new(), last_close:None, last_mark:None,
            exhausted: false, entry_suppressed: false, bars:0, signals:0, orders:0, fee_cents:0}
    }

    pub(super) fn exhausts_at(&self, equity: f64) -> bool {
        self.plan.stop_on_exhaustion && self.baseline.is_some() && equity <= 0.0
    }

    pub(super) fn exhausted(&self) -> bool { self.exhausted }

    pub(super) fn ended_before(&self, opened: i64) -> bool { opened >= self.plan.end }

    pub(super) fn before_bar(&mut self, bar: Bar, cash: f64, position: Option<Position>, point_value: f64) -> Result<()> {
        if !(self.plan.origin <= bar.start && bar.start < bar.end && bar.end <= self.plan.authorized_end)
            || self.last_close.is_some_and(|close| bar.start < close)
        {
            return Err(invalid("source_scoring_bar_outside_authorized_read"));
        }
        if [self.plan.start, self.plan.end].into_iter().any(|boundary| bar.start < boundary && boundary < bar.end) {
            return Err(invalid("source_scoring_boundary_splits_bar"));
        }
        if bar.start >= self.plan.end { return Err(invalid("source_scoring_replay_after_score_end")); }
        if bar.start >= self.plan.start && self.baseline.is_none() {
            let (observed_at, cash, mark) = if bar.start == self.plan.start {
                (bar.start, cash, bar.open)
            } else if let Some(last) = self.last_mark.filter(|last| last.closed <= self.plan.start)
                && let Some(calendar) = &self.plan.calendar {
                calendar.assert_gap(last.closed,bar.start)?;
                (last.closed,last.cash,last.price)
            } else { return Err(invalid("source_scoring_start_bar_missing")); };
            let mut equity = cash;
            if let Some(position) = position {
                let unrealized = position.side.direction() * point_value * (mark - position.price);
                equity += unrealized;
                self.carry = Some(Carry { position, pnl:unrealized - self.plan.fee });
            }
            self.baseline = Some(json!({"timestamp":utc_clock(self.plan.start),"markObservedAt":utc_clock(observed_at),
                "cash":cash,"equity":equity,"mark":mark}));
            self.peak = equity;
        }
        Ok(())
    }

    pub(super) fn after_bar(&mut self, bar: Bar, cash: f64, equity: f64, events: &[Value], trades: &[Value],
                            entry_suppressed: bool) -> Result<()> {
        self.last_close = Some(bar.end);
        if let Some(calendar) = &mut self.plan.calendar {
            calendar.observe(bar, equity)?;
            self.last_mark = Some(Mark { closed: bar.end, cash, equity, price: bar.close });
        }
        if bar.start < self.plan.start { return Ok(()); }
        let baseline = self.baseline.as_ref().and_then(|baseline|baseline["equity"].as_f64())
            .ok_or_else(||invalid("source_scoring_invalid_close"))?;
        if bar.end > self.plan.end { return Err(invalid("source_scoring_invalid_close")); }
        let signals = events.iter().filter(|event| event[0] == "SIGNAL").count();
        let entries = events.iter().filter(|event| event[0] == "FILL").count();
        if entry_suppressed && (equity > 0.0 || signals != 1 || trades.is_empty() || entries != 0) {
            return Err(invalid("source_scoring_exhaustion_entry_accounting"));
        }
        self.exhausted = self.exhausts_at(equity);
        self.entry_suppressed |= entry_suppressed;
        self.signals += signals;
        self.orders += trades.len() + entries;
        self.fee_cents += (trades.len() + entries) as u64 * (self.plan.fee * 100.0).round() as u64;
        for trade in trades {
            let entry = clock(&trade["entryTime"])?;
            let exit = clock(&trade["exitTime"])?;
            let lifecycle = trade["pnl"].as_f64().ok_or_else(||invalid("source scoring requires settled trade PnL"))?;
            let fee = trade["commission"].as_f64().ok_or_else(||invalid("source scoring requires settled trade commission"))?;
            if (fee - 2.0 * self.plan.fee).abs() > 1e-8 { return Err(invalid("source_scoring_unexpected_trade_fee")); }
            let mut window_pnl = lifecycle;
            let carried = self.carry.is_some_and(|carry| carry.position.entered == entry);
            if carried {
                let carry = self.carry.take().expect("matched source carry");
                if trade["side"] != carry.position.side.position() {
                    return Err(invalid("source_scoring_carry_identity_mismatch"));
                }
                window_pnl -= carry.pnl;
            } else if entry < self.plan.start {
                return Err(invalid("source_scoring_unmatched_prefix_trade"));
            }
            self.trades.push(json!({"entryTime":utc_clock(entry),"exitTime":utc_clock(exit),"lifecyclePnl":lifecycle,
                "windowPnl":window_pnl,"windowCommission":if carried {fee-self.plan.fee} else {fee},
                "carriedAtScoreStart":carried,"holdingSeconds":(exit-entry.max(self.plan.start)) as f64}));
        }
        self.ending = Some((bar.end, cash, equity));
        self.peak = self.peak.max(equity);
        let drawdown = self.peak - equity;
        self.max_drawdown = self.max_drawdown.max(drawdown);
        if self.peak > 0.0 { self.max_drawdown_pct = self.max_drawdown_pct.max(drawdown/self.peak); }
        let start_equity = self.days.last_key_value().map_or(baseline, |(_, day)|day.equity);
        let day = self.days.entry(market_day(bar)).or_insert(Day {start_equity, equity, observed:0, last_close:bar.end, drawdown});
        day.equity = equity;
        day.observed += 1;
        day.last_close = bar.end;
        day.drawdown = drawdown;
        self.bars += 1;
        Ok(())
    }

    pub(super) fn finish(self) -> Result<Value> {
        let (baseline, (closed, cash, equity)) = match (self.baseline, self.ending) {
            (Some(baseline), Some(ending)) => (baseline, ending),
            (None, None) if matches!(self.plan.calendar, Some(Calendar::Certified(_))) => {
                let last = self.last_mark.filter(|last| last.closed <= self.plan.start)
                    .ok_or_else(||invalid("source_scoring_incomplete_window"))?;
                let baseline = json!({"timestamp":utc_clock(self.plan.start),"markObservedAt":utc_clock(last.closed),
                    "cash":last.cash,"equity":last.equity,"mark":last.price});
                (baseline,(last.closed,last.cash,last.equity))
            }
            _ => return Err(invalid("source_scoring_incomplete_window")),
        };
        let actual_end = if self.exhausted {
            if let Some(calendar) = &self.plan.calendar { calendar.validate_terminal()?; }
            closed
        } else {
            self.plan.end
        };
        if closed != actual_end {
            self.plan.calendar.as_ref().ok_or_else(||invalid("source_scoring_incomplete_window"))?
                .assert_gap(closed,actual_end)?;
        }
        let initial = baseline["equity"].as_f64().expect("scored equity baseline");
        let pnl = equity - initial;
        let mut equity_curve = Vec::new();
        let mut drawdown_curve = Vec::new();
        let mut rows = Vec::new();
        for (label, day) in self.days {
            equity_curve.push(json!({"time":utc_clock(day.last_close),"value":day.equity}));
            drawdown_curve.push(json!({"time":utc_clock(day.last_close),"value":day.drawdown}));
            rows.push(json!({"date":date(label),"observedBarCount":day.observed,"startEquity":day.start_equity,
                "equity":day.equity,"pnl":day.equity-day.start_equity}));
        }
        let stamp = utc_clock(actual_end);
        let mut score = json!({"schemaVersion":"source-window-accounting.v1","contractHash":self.plan.hash,
            "baseline":baseline,"ending":{"timestamp":stamp,"markObservedAt":utc_clock(closed),"cash":cash,"equity":equity},
            "asOf":stamp,"netPnl":pnl,"return":(initial>0.0 && !self.exhausted).then(||pnl/initial),
            "maxDrawdown":self.max_drawdown,"maxDrawdownPct":self.max_drawdown_pct,"scoredBars":self.bars,
            "activityCounts":{"signals":self.signals,"entrySignals":self.signals,"filledOrders":self.orders},
            "closedTradeAttributions":self.trades,"openCarry":self.carry.map(|carry|json!({
                "entryTime":utc_clock(carry.position.entered),"side":carry.position.side.position(),"preWindowPnl":carry.pnl})),
            "lifecycleTradeRecordsUnchanged":true,"windowCommission":self.fee_cents as f64/100.0,
            "dataDayEquity":rows,"equityCurve":equity_curve,"drawdownCurve":drawdown_curve,
            "curveSampling":"OBSERVED_DATA_DAY_LAST_CLOSE","drawdownObservation":"ALL_SCORED_BAR_CLOSES"});
        if self.exhausted {
            score["termination"] = json!({"reason":"ACCOUNT_EQUITY_EXHAUSTED","observedAt":stamp,
                "cash":cash,"equity":equity,"requestedEndExclusive":utc_clock(self.plan.end),
                "entrySuppressed":self.entry_suppressed});
        } else if let Some(calendar) = self.plan.calendar {
            score["sourceSessionEvidence"] = calendar.finish()?;
        }
        Ok(score)
    }
}
