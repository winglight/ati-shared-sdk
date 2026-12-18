//! Studio account observations for the fixed, rule-free BBE75 account.

use chrono::{DateTime, SecondsFormat};
use serde::Serialize;
use sha2::{Digest, Sha256};

use super::{Bar, Side, portfolio::account_risk::{Action, Observation, State}};
use crate::{Result, invalid};

const DAY: i64 = 86_400;

pub(super) fn utc_clock(epoch: i64) -> String {
    DateTime::from_timestamp(epoch, 0)
        .expect("validated recorded clock")
        .to_rfc3339_opts(SecondsFormat::Secs, false)
}

pub(super) fn market_day(bar: Bar) -> i64 {
    local_open_clock(bar).div_euclid(DAY)
}

pub(super) fn market_close_day(bar: Bar) -> i64 {
    (local_open_clock(bar) + bar.end - bar.start).div_euclid(DAY)
}

pub(super) fn market_time_day(bar: Bar, epoch: i64) -> i64 {
    (local_open_clock(bar) + epoch - bar.start).div_euclid(DAY)
}

pub(super) fn regular_hours(bar: Bar) -> bool {
    if bar.source_flags & super::CRYPTO_UTC != 0 { return false; }
    let clock = local_open_clock(bar);
    (clock.div_euclid(DAY) + 3).rem_euclid(7) < 5
        && (34_200..57_600).contains(&clock.rem_euclid(DAY))
}

fn local_open_clock(bar: Bar) -> i64 {
    if bar.source_flags & super::CRYPTO_UTC != 0 { return bar.start; }
    let offset = (bar.end.rem_euclid(DAY) - i64::from(bar.ny_close_second)).rem_euclid(DAY);
    bar.start - offset
}

pub(super) fn date(day: i64) -> String {
    DateTime::from_timestamp(day * DAY, 0)
        .expect("validated recorded day")
        .date_naive()
        .to_string()
}

pub(super) fn source_key(time: i64, side: Side, price: f64, reference: f64) -> String {
    let rule = if side == Side::Long {
        "main:long"
    } else {
        "main:short"
    };
    let identity = serde_json::json!({
        "action": side.action(), "barIndex": 1, "confidence": 1,
        "entryPrice": price, "matchedRuleIds": [rule], "price": price,
        "reason": rule, "referenceLevels": {"structureExtreme": reference},
        "replaySource": "signal_rule_engine_dsl_v3", "side": side, "symbol": "MNQ",
        "timeframe": "1m", "timestamp": utc_clock(time).replace('T', " "),
    });
    format!("{:x}", Sha256::digest(format!("{identity}:0")))
}

// Field order is the canonical sorted-key Studio journal encoding.
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct BarClock<'a> {
    #[serde(skip_serializing_if = "Option::is_none")]
    end: Option<&'a str>,
    timestamp: &'a str,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct Held<'a> {
    entry_price: f64,
    point_value: f64,
    quantity: f64,
    side: &'static str,
    source_signal_key: &'a str,
}

#[derive(Clone, Copy)]
pub(super) struct PositionObservation<'a> {
    pub(super) point_value: f64,
    pub(super) side: Side,
    pub(super) entry_price: f64,
    pub(super) quantity: f64,
    pub(super) source_key: &'a str,
}

impl<'a> From<PositionObservation<'a>> for Held<'a> {
    fn from(lot: PositionObservation<'a>) -> Self {
        Self { entry_price:lot.entry_price,point_value:lot.point_value,quantity:lot.quantity,
            side:lot.side.position(),source_signal_key:lot.source_key }
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct Advance<'a> {
    action: &'static str,
    balance: f64,
    bar_clock: BarClock<'a>,
    effective_daily_loss_amount: Option<f64>,
    equity: f64,
    equity_floor: Option<f64>,
    event_time: &'a str,
    hard_breach: bool,
    kind: &'static str,
    new_hard_breach: bool,
    new_session_lock: bool,
    phase: &'static str,
    position: Option<Held<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    positions: Option<Vec<Held<'a>>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    post_fill_source_signal_keys: Option<&'a [&'a str]>,
    sequence: usize,
    session_date: &'a str,
    session_locked: bool,
    session_start_balance: f64,
    source_signal_key: Option<&'a str>,
    timestamp: &'a str,
}

#[derive(Serialize)]
#[serde(tag = "kind", rename_all = "camelCase")]
pub(super) enum Step {
    Advance { row: serde_json::Value },
    Fill { time: i64, day: i64, timezone: String, source_key: String },
    Settlement { time: i64 },
    Admission { time: i64, occurrence: usize, paired: bool },
    RiskBlocked { time: i64, occurrence: usize, paired: bool },
    Blocked { time: i64, occurrence: usize, blocker: String, after_close_fill: bool },
    PendingBlocked { time: i64, occurrence: usize },
    AccountBlocked { time: i64, occurrence: usize },
    PolicyBlocked { time: i64, occurrence: usize, reason: &'static str },
    CapacitySources { time: i64, sources: Vec<usize>, observation: serde_json::Value },
    CapacityRegate { time: i64, occurrence: usize, reason: &'static str, observation: serde_json::Value },
    CapacityCancelled { time: i64, source_key: String, reason: &'static str },
    EntryRejected { time: i64, source_key: String },
    Unadmitted { time: i64, occurrence: usize },
    AccountCancelled { time: i64, source_key: String },
    EntryExpired { time: i64, source_key: String },
    EntryNotApplied { time: i64, source_key: String, at_close: bool },
    GeometryRejected { time: i64, source_key: String, reason: &'static str, geometry: serde_json::Value },
    EntryEndOfWindow,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct AccountReceipt {
    pub(super) advance_count: usize,
    pub(super) advance_digest: String,
    pub(super) final_sequence: usize,
    pub(super) steps: Vec<(usize, Step)>,
}

pub(super) struct Account {
    sequence: usize,
    count: usize,
    matching_fills: usize,
    digest: Sha256,
    canonical: Vec<u8>,
    steps: Vec<(usize, Step)>,
    day: Option<i64>,
    day_label: String,
    start_balance: f64,
    last_balance: f64,
}

pub(super) struct Clock {
    pub(super) day: i64,
    open_iso: String,
    open_text: String,
    close_text: String,
    explicit_end: bool,
}

impl Clock {
    pub fn daily(bar: Bar, opened: i64, observed: i64) -> Self {
        let local = DateTime::from_timestamp(observed, 0).expect("validated daily account timestamp")
            .with_timezone(&chrono_tz::America::Chicago).naive_local().and_utc().timestamp();
        Self {day:(local + 7 * 3600).div_euclid(DAY), open_iso:utc_clock(observed),
            open_text:utc_clock(opened).replace('T', " "), close_text:utc_clock(bar.end).replace('T', " "), explicit_end:true}
    }

    pub fn new(bar: Bar) -> Self {
        let open_iso = utc_clock(bar.start);
        Self {
            // The Chicago 17:00 reopen is New York 18:00 for this calendar.
            day: if bar.source_flags & super::CRYPTO_UTC != 0 { bar.start.div_euclid(DAY) }
                else { (local_open_clock(bar) + 6 * 3600).div_euclid(DAY) },
            open_text: open_iso.replace('T', " "),
            close_text: utc_clock(bar.end).replace('T', " "),
            explicit_end: bar.source_flags & super::EXPLICIT_END != 0,
            open_iso,
        }
    }
}

impl Account {
    pub fn new(cash: f64) -> Self {
        Self {
            sequence: 0,
            count: 0,
            matching_fills: 0,
            digest: Sha256::new(),
            canonical: Vec::with_capacity(1024),
            steps: Vec::new(),
            day: None,
            day_label: String::new(),
            start_balance: cash,
            last_balance: cash,
        }
    }

    pub fn event(&mut self, event: Step) {
        let before = self.sequence;
        self.sequence += match event {
            Step::Fill { .. } | Step::AccountBlocked { .. } => 2,
            Step::Admission { paired, .. } => if paired { 1 } else { 3 },
            Step::RiskBlocked { paired, .. } => usize::from(!paired),
            Step::Unadmitted { .. } | Step::CapacitySources { .. } => 0,
            Step::Settlement { .. } | Step::Blocked { .. } | Step::PendingBlocked { .. }
            | Step::EntryExpired { .. } | Step::EntryEndOfWindow
            | Step::AccountCancelled { .. } | Step::EntryNotApplied { .. } | Step::GeometryRejected { .. }
            | Step::PolicyBlocked { .. } | Step::CapacityRegate { .. } | Step::EntryRejected { .. } | Step::CapacityCancelled { .. } => 1,
            Step::Advance { .. } => unreachable!("use observation to bind an advance"),
        };
        self.steps.push((before, event));
    }

    pub fn observe(
        &mut self,
        clock: &Clock,
        position: Option<PositionObservation<'_>>,
        balance: f64,
        equity: f64,
        first_post_fill: bool,
        referenced: bool,
        limits: Option<(&State<'_>, &Observation)>,
    ) -> Result<()> {
        self.observe_exposure(clock,position,None,&[],balance,equity,first_post_fill,referenced,limits)
    }

    pub(super) fn observe_positions(&mut self, clock: &Clock, positions: &[PositionObservation<'_>], post_fill: &[&str],
                                    balance: f64, equity: f64, referenced: bool,
                                    limits: Option<(&State<'_>, &Observation)>) -> Result<()> {
        self.observe_exposure(clock,None,Some(positions),post_fill,balance,equity,!post_fill.is_empty(),referenced,limits)
    }

    pub(super) fn observe_matched_fill(&mut self, clock: &Clock, position: PositionObservation<'_>,
                                      balance: f64, equity: f64) -> Result<()> {
        self.observe(clock, Some(position), balance, equity, true, false, None)?;
        self.matching_fills += 1;
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn observe_exposure(&mut self, clock: &Clock, position: Option<PositionObservation<'_>>,
                        portfolio: Option<&[PositionObservation<'_>]>, post_fill: &[&str], balance: f64, equity: f64,
                        first_post_fill: bool, referenced: bool, limits: Option<(&State<'_>, &Observation)>) -> Result<()> {
        let new_session = self.day != Some(clock.day);
        if new_session {
            self.day = Some(clock.day);
            self.day_label = date(clock.day);
            self.start_balance = self.last_balance;
        }
        self.sequence += 1;
        self.count += 1;
        let source = position.map(|lot| lot.source_key);
        let row = Advance {
            action: limits.and_then(|(limits, _)| limits.action()).map_or("allow", Action::liquidation),
            balance,
            bar_clock: BarClock {
                end: clock.explicit_end.then_some(&clock.close_text),
                timestamp: &clock.open_text,
            },
            effective_daily_loss_amount: limits.and_then(|(limits, _)| limits.session_loss()),
            equity,
            equity_floor: limits.and_then(|(limits, _)| limits.floor()),
            event_time: &clock.close_text,
            hard_breach: limits.is_some_and(|(limits, _)| limits.halted()),
            kind: "advance",
            new_hard_breach: limits.is_some_and(|(_, observation)| observation.new_hard_breach),
            new_session_lock: limits.is_some_and(|(_, observation)| observation.new_session_lock),
            phase: if first_post_fill {
                "post_fill_account_observation"
            } else {
                "bar_account_observation"
            },
            position: position.map(Held::from),
            positions: portfolio.map(|positions|positions.iter().copied().map(Held::from).collect()),
            post_fill_source_signal_keys: portfolio.map(|_|post_fill),
            sequence: self.sequence,
            session_date: &self.day_label,
            session_locked: limits.is_some_and(|(limits, _)| limits.session_locked()),
            session_start_balance: limits.map_or(self.start_balance, |(limits, _)| limits.session_start_balance()),
            source_signal_key: source,
            timestamp: &clock.open_iso,
        };
        self.canonical.clear();
        serde_json::to_writer(&mut self.canonical, &row)?;
        self.digest.update(&self.canonical);
        self.digest.update(b"\n");
        if new_session || self.last_balance != balance || first_post_fill || referenced
            || limits.is_some_and(|(_, observation)| observation.changed) {
            self.steps.push((
                self.sequence - 1,
                Step::Advance {
                    row: serde_json::to_value(row)?,
                },
            ));
        }
        self.last_balance = balance;
        Ok(())
    }

    pub fn finish(self, expected: usize) -> Result<AccountReceipt> {
        if self.count != 2 * expected + self.matching_fills {
            return Err(invalid("incomplete recorded account observations"));
        }
        self.receipt()
    }

    pub(super) fn finish_portfolio(self, expected: usize) -> Result<AccountReceipt> {
        if self.count < 2 * expected { return Err(invalid("incomplete recorded portfolio account observations")); }
        self.receipt()
    }

    fn receipt(self) -> Result<AccountReceipt> {
        Ok(AccountReceipt {
            advance_count: self.count,
            advance_digest: format!("{:x}", self.digest.finalize()),
            final_sequence: self.sequence,
            steps: self.steps,
        })
    }
}
