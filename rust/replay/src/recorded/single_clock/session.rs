use std::{collections::BTreeSet, sync::Arc};

use chrono::{DateTime, SecondsFormat};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid};

use super::Bar;

const MICROS: i64 = 1_000_000;
pub(super) const RESEARCH_OVERNIGHT: &str = "research.frozen.overnight";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    schema_version: String,
    no_entry_before_close_minutes: f64,
    force_close_before_close_minutes: f64,
    liquidation_price_policy: Option<String>,
}

struct Session {
    open: i64,
    close: i64,
    intervals: Vec<(i64, i64)>,
}

pub(super) struct Policies(Vec<Policy>);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(in crate::recorded) struct FixedCalendar {
    policy: Value,
    rows: Vec<(i64,i64)>,
}

struct Policy {
    sessions: Arc<[Session]>,
    entry_offset: i64,
    close_offset: i64,
    deadline_open: bool,
    deadline_close: bool,
    width: i64,
    rule: &'static str,
    liquidate: bool,
    fixed: Option<Value>,
}

pub(super) struct Liquidation<'a> {
    session: &'a Session,
    pub(super) time: i64,
    pub(super) price: f64,
    pub(super) opening: bool,
    cutoff: i64,
    pub(super) rule: &'static str,
}

impl Liquidation<'_> {
    pub(super) const REASON: &'static str = "no_overnight_positions";

    pub(super) fn evidence(&self) -> Value {
        json!({"price":self.price,"timestamp":iso(self.time * MICROS),
            "sessionOpen":iso(self.session.open),"sessionClose":iso(self.session.close),
            "forceCloseCutoff":iso(self.cutoff),"priceSource":if self.opening {"open"} else {"close"},
            "ruleId":self.rule,"reason":Self::REASON})
    }
}

fn stamp(value: &Value) -> Result<i64> {
    let value = value.as_str().ok_or_else(|| invalid("frozen session clock must be timezone-aware"))?;
    let clock = DateTime::parse_from_rfc3339(&value.replacen(' ', "T", 1))?;
    Ok(clock.timestamp_micros())
}

fn iso(micros: i64) -> String {
    DateTime::from_timestamp_micros(micros).expect("validated session clock")
        .to_rfc3339_opts(if micros.rem_euclid(MICROS) == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros }, false)
}

fn minutes(value: f64) -> Result<i64> {
    let micros = (value * 60.0 * MICROS as f64).round_ties_even();
    if !micros.is_finite() || !(0.0..(i64::MAX as f64)).contains(&micros) {
        return Err(invalid("invalid Studio session margin"));
    }
    Ok(micros as i64)
}

impl Session {
    fn parse(row: &Value) -> Result<(Self, i64)> {
        let open = stamp(&row["sessionOpen"])?;
        let close = stamp(&row["sessionClose"])?;
        if open >= close { return Err(invalid("frozen Studio session has invalid boundaries")); }
        let label = row.get("startTime").map(stamp).transpose()?.unwrap_or(open);
        let mut intervals: Vec<(i64, i64)> = Vec::new();
        if let Some(raw) = row.get("matchingIntervals") {
            let raw = raw.as_array().filter(|rows| !rows.is_empty())
                .ok_or_else(|| invalid("frozen Studio matching intervals must be nonempty"))?;
            for interval in raw {
                let start = stamp(&interval["startTime"])?;
                let end = stamp(&interval["endTime"])?;
                if start < open || start >= end || end > close || intervals.last().is_some_and(|(_, last)| *last > start) {
                    return Err(invalid("invalid frozen Studio matching interval"));
                }
                if let Some((_, previous_end)) = intervals.last_mut().filter(|(_, previous_end)| *previous_end == start) {
                    *previous_end = end;
                } else {
                    intervals.push((start, end));
                }
            }
            if intervals.first().map(|(start, _)| *start) != Some(open) || intervals.last().map(|(_, end)| *end) != Some(close) {
                return Err(invalid("matching intervals must span their frozen Studio session"));
            }
        }
        if intervals.len() == 1 { intervals.clear(); }
        Ok((Self { open, close, intervals }, label))
    }

    fn is_matching(&self, time: i64) -> bool {
        if self.intervals.is_empty() { return (self.open..self.close).contains(&time); }
        self.intervals.iter().any(|&(left, right)| (left..right).contains(&time))
    }

    fn observes_bar(&self, start: i64, end: i64) -> bool {
        self.intervals.is_empty() || self.intervals.iter().any(|&(left, right)| left <= start && start < end && end <= right)
    }
}

fn risk_offsets(params: &Value) -> Result<(f64, f64)> {
    if params.as_object().is_some_and(|map| map.keys().any(|key|
        !matches!(key.as_str(), "noEntryBeforeCloseMinutes" | "forceCloseBeforeCloseMinutes" | "fixedSession"))) {
        return Err(invalid("unsupported Studio overnight risk schedule"));
    }
    let read = |key, default| if params[key].is_null() { Ok(default) } else {
        params[key].as_f64().ok_or_else(|| invalid("invalid Studio overnight risk margin"))
    };
    let entry = read("noEntryBeforeCloseMinutes", 5.0)?;
    let exit = read("forceCloseBeforeCloseMinutes", 1.0)?;
    if entry < exit { return Err(invalid("invalid Studio overnight risk margin order")); }
    minutes(entry)?;
    minutes(exit)?;
    Ok((entry, exit))
}

fn fixed_identity(value: &Value) -> Value {
    let mut policy = value.clone();
    if let Some(days) = policy["weekdays"].as_array_mut() {
        days.sort_by_key(Value::as_u64);
    }
    policy
}

fn exchange_sessions(execution: &Value, symbol: &str) -> Result<Arc<[Session]>> {
    let profile = &execution["noOvernightSessionProfile"];
    if execution["researchObservedBarPolicy"].is_object() {
        let policy = &execution["researchObservedBarPolicy"];
        if profile["schemaVersion"] != "research-observed-bar-days.v1"
            || profile["source"] != "OBSERVED_PINNED_PRIMARY_BAR_DATES" || profile["policy"] != *policy
            || execution["noOvernightSessionWindows"].as_array().is_none_or(|rows| {
                rows.iter().any(|row| row["boundaryBasis"] != "EXPLICIT_STRATEGY_FLAT_CLOCK")
            })
        {
            return Err(invalid("observed_bar_days_source_binding_mismatch"));
        }
        return parse_sessions(&execution["noOvernightSessionWindows"], symbol);
    }
    if profile["schemaVersion"] != "no-overnight-session-calendar.v1"
        || profile["source"] != "studio-market-data.exact-session-coverage"
        || !matches!(profile["session"].as_str(), Some("RTH" | "ETH"))
        || (!execution["marketSession"].is_null() && execution["marketSession"] != profile["session"]) {
        return Err(invalid("missing matching frozen Studio calendar proof"));
    }
    parse_sessions(&execution["noOvernightSessionWindows"],symbol)
}

fn parse_sessions(rows: &Value, symbol: &str) -> Result<Arc<[Session]>> {
    let rows = rows.as_array().ok_or_else(|| invalid("frozen Studio exchange sessions are required"))?;
    let mut labels = BTreeSet::new();
    let mut sessions = Vec::new();
    for row in rows.iter().filter(|row| row["symbol"].as_str().is_none_or(|value| {
        value.trim().is_empty() || value.trim().eq_ignore_ascii_case(symbol)
    })) {
        let (session, label) = Session::parse(row)?;
        if !labels.insert(label) { return Err(invalid("frozen Studio session labels must be unique")); }
        sessions.push(session);
    }
    sessions.sort_by_key(|session| session.open);
    if sessions.is_empty() || sessions.windows(2).any(|pair| pair[0].close > pair[1].open) {
        return Err(invalid("missing or overlapping frozen Studio sessions"));
    }
    Ok(sessions.into())
}

pub(in crate::recorded) struct CandidateCalendar(Arc<[Session]>);

impl CandidateCalendar {
    pub(super) fn from_request(request: &Value, symbol: &str) -> Result<Self> {
        parse_sessions(&request["execution"]["researchSessionWindows"], symbol).map(Self)
    }

    pub(in crate::recorded) fn validate(&self, bar: Bar, candidate: &Value) -> Result<f64> {
        if candidate["candidateClockProfile"] != "RTH_1M_TO_5M_V1" {
            return Err(invalid("candidate_clock_metadata_profile_mismatch"));
        }
        if candidate["candidateTimeframe"] != "5m" {
            return Err(invalid("candidate_clock_metadata_timeframe_mismatch"));
        }
        let label = bar.start * MICROS;
        let completion = bar.end * MICROS;
        let event = stamp(&candidate["candidateEventTime"])?;
        let available = candidate.get("candidateAvailableAt").map(stamp).transpose()?.unwrap_or(completion);
        if available != completion || completion != label + 60 * MICROS || event != completion - 300 * MICROS {
            return Err(invalid("candidate_clock_execution_alignment_invalid"));
        }
        let session = self.0.partition_point(|session| session.open <= label).checked_sub(1)
            .map(|index| &self.0[index]).filter(|session| label < session.close)
            .ok_or_else(|| invalid("candidate_clock_bound_session_missing"))?;
        if event < session.open + 900 * MICROS || available >= session.close || (event - session.open) % (300 * MICROS) != 0 {
            return Err(invalid("candidate_clock_session_alignment_invalid"));
        }
        candidate["candidateAtr20"].as_f64().filter(|atr| atr.is_finite() && *atr > 0.0)
            .ok_or_else(|| invalid("candidate_clock_native_atr20_missing_or_invalid"))
    }
}

#[cfg(test)]
mod candidate_clock_tests {
    use super::*;

    #[test]
    fn rth_candidate_validates_independent_identity_before_early_close() {
        let request = json!({"execution":{"researchSessionWindows":[{
            "sessionOpen":"2025-11-28T14:30:00Z", "sessionClose":"2025-11-28T18:00:00Z", "symbol":"MNQ"
        }]}});
        let calendar = CandidateCalendar::from_request(&request, "MNQ").unwrap();
        let bar_at = |clock: &str| {
            let start = DateTime::parse_from_rfc3339(clock).unwrap().timestamp();
            Bar {start, end:start+60, open:100.0, high:101.0, low:99.0, close:100.0,
                volume:1.0, ny_close_second:0, source_flags:0}
        };
        let mut metadata = json!({"candidateTimeframe":"5m","candidateClockProfile":"RTH_1M_TO_5M_V1",
            "candidateEventTime":"2025-11-28T14:45:00Z","candidateAtr20":5.25});
        let accepted = bar_at("2025-11-28T14:49:00Z");
        assert_eq!(calendar.validate(accepted, &metadata).unwrap(), 5.25);
        metadata["candidateAvailableAt"] = json!("2025-11-28T14:51:00Z");
        assert!(calendar.validate(accepted, &metadata).unwrap_err().to_string().contains("execution_alignment"));
        metadata["candidateAvailableAt"] = json!("2025-11-28T18:00:00Z");
        metadata["candidateEventTime"] = json!("2025-11-28T17:55:00Z");
        assert!(calendar.validate(bar_at("2025-11-28T17:59:00Z"), &metadata)
            .unwrap_err().to_string().contains("session_alignment"));
    }
}

impl FixedCalendar {
    fn sessions(&self, policy: &Value) -> Result<Arc<[Session]>> {
        if self.policy != *policy || self.rows.windows(2).any(|rows| rows[0].1 > rows[1].0) {
            return Err(invalid("fixed risk calendar differs from the frozen account policy"));
        }
        let micros = |value: i64| value.checked_mul(MICROS).filter(|&time| DateTime::from_timestamp_micros(time).is_some())
            .ok_or_else(|| invalid("invalid fixed risk calendar clock"));
        let sessions = self.rows.iter().map(|&(open,close)| {
            if open >= close { return Err(invalid("invalid fixed risk session boundaries")); }
            Ok(Session {open:micros(open)?,close:micros(close)?,intervals:Vec::new()})
        }).collect::<Result<Vec<_>>>()?;
        Ok(sessions.into())
    }
}

impl Policies {
    pub(super) fn compile(execution: &Value, risk: Option<&Value>, fixed_calendar: Option<&FixedCalendar>,
                          symbol: &str, width: i64, admission: bool) -> Result<Option<Self>> {
        let mut parameters = Vec::new();
        let observed = execution["researchObservedBarPolicy"].is_object();
        let flat = execution["hardLimits"]["overnightAllowed"] == false;
        let research = flat || execution["hardLimits"]["rthOnly"] == true;
        if research {
            parameters.push((RESEARCH_OVERNIGHT,0.0,0.0,false,false,None));
        }
        if !execution["strategySessionClose"].is_null() {
            let cfg: Config = serde_json::from_value(execution["strategySessionClose"].clone())?;
            if cfg.schema_version != "strategy-session-close.v1"
                || cfg.no_entry_before_close_minutes < cfg.force_close_before_close_minutes
                || !matches!(cfg.liquidation_price_policy.as_deref(), None | Some("deadline_bar_open" | "deadline_bar_close")) {
                return Err(invalid("invalid Studio session close contract"));
            }
            parameters.push(("strategy.session_close", cfg.no_entry_before_close_minutes,
                cfg.force_close_before_close_minutes, cfg.liquidation_price_policy.as_deref() == Some("deadline_bar_open"),
                cfg.liquidation_price_policy.as_deref() == Some("deadline_bar_close"), None));
        }
        let mut overnight: Option<(f64,f64,Option<Value>)> = None;
        if let Some(risk) = risk.filter(|spec| spec["enabled"] != false) {
            for group in risk["rules"].as_object().into_iter().flatten().map(|(_, group)|group) {
                for rule in group.as_array().into_iter().flatten().filter(|rule| rule["type"] == "no_overnight_positions" && rule["enabled"] != false) {
                    let (entry, exit) = risk_offsets(&rule["params"])?;
                    let fixed = rule["params"].get("fixedSession").map(fixed_identity);
                    overnight = Some(match overnight {
                        Some((previous_entry,previous_exit,previous_fixed)) if previous_fixed == fixed =>
                            (entry.max(previous_entry),exit.max(previous_exit),fixed),
                        Some(_) => return Err(invalid("inconsistent fixed session policies in frozen risk")),
                        None => (entry,exit,fixed),
                    });
                }
            }
        }
        if let Some((entry, exit, fixed)) = overnight { parameters.push(("no_overnight_positions",entry,exit,false,false,fixed)); }
        if parameters.is_empty() { return Ok(None); }
        let needs_exchange = parameters.iter().any(|(rule,_,_,_,_,fixed)|*rule!=RESEARCH_OVERNIGHT && fixed.is_none());
        if admission && (needs_exchange && execution["noOvernightSessionWindows"].is_null()
            || observed && execution["researchSessionWindows"].is_null()) {
            return Ok(None);
        }
        let exchange = needs_exchange.then(||exchange_sessions(execution,symbol)).transpose()?;
        let research = research.then(||parse_sessions(&execution["researchSessionWindows"],symbol)).transpose()?;
        let policies = parameters.into_iter().map(|(rule, entry, exit, deadline_open, deadline_close, fixed)| {
            let sessions = if rule == RESEARCH_OVERNIGHT {
                research.as_ref().expect("frozen research calendar").clone()
            } else if let Some(policy) = &fixed {
                fixed_calendar.ok_or_else(||invalid("missing frozen fixed risk calendar"))?.sessions(policy)?
            } else {exchange.as_ref().expect("frozen exchange sessions").clone()};
            Ok(Policy {sessions,entry_offset:minutes(entry)?,close_offset:minutes(exit)?,
                deadline_open:deadline_open || observed && !deadline_close,deadline_close,width,rule,
                liquidate:rule != RESEARCH_OVERNIGHT || flat,fixed})
        }).collect::<Result<Vec<_>>>()?;
        Ok(Some(Self(policies)))
    }

    pub(super) fn entry_allowed(&self, time: i64, at_close: bool) -> bool {
        self.0.iter().all(|policy| policy.entry_allowed(time, at_close))
    }

    pub(super) fn permits_pending_entry(&self, submitted: i64, now: i64) -> bool {
        self.0.iter().all(|policy| policy.permits_pending_entry(submitted, now))
    }

    pub(super) fn liquidation(&self, bar: Bar, entered: i64) -> Result<Option<Liquidation<'_>>> {
        let mut earliest: Option<Liquidation<'_>> = None;
        for policy in self.0.iter().filter(|policy|policy.liquidate) {
            if let Some(candidate) = policy.liquidation(bar, entered)?
                && earliest.as_ref().is_none_or(|current| candidate.time < current.time) {
                earliest = Some(candidate);
            }
        }
        Ok(earliest)
    }

    pub(super) fn assert_complete(&self, entered: i64, requested_end: i64) -> Result<()> {
        for policy in self.0.iter().filter(|policy|policy.liquidate) { policy.assert_complete(entered, requested_end)?; }
        Ok(())
    }

    pub(super) fn risk_evidence(&self, id: &str, scope: &str, symbol: &str, timestamp: i64, params: &Value) -> Result<Value> {
        let (entry, exit) = risk_offsets(params)?;
        let policy = self.0.iter().find(|policy| policy.rule == "no_overnight_positions")
            .ok_or_else(|| invalid("overnight risk decision has no frozen session policy"))?;
        let time = timestamp * MICROS;
        let session = policy.at(time).map(|index| &policy.sessions[index])
            .ok_or_else(|| invalid("overnight risk approval is outside frozen sessions"))?;
        let cutoff = session.close - minutes(entry)?;
        let liquidation = session.close - minutes(exit)?;
        if time >= cutoff || !session.is_matching(time) || liquidation < session.open {
            return Err(invalid("overnight risk approval conflicts with frozen entry cutoff"));
        }
        let mut result = json!({"ruleId":id,"type":"no_overnight_positions","scope":scope,"decision":"allow",
            "reason":"inside the selected exchange session","reasonCode":"SESSION_ALLOWED","action":null,
            "metrics":{"symbol":symbol,"calendarSource":"explicit_session_windows","noEntryBeforeCloseMinutes":entry,
                "forceCloseBeforeCloseMinutes":exit,"timestamp":iso(time),"sessionOpen":iso(session.open),
                "sessionClose":iso(session.close),"noEntryCutoff":iso(cutoff),"forceCloseCutoff":iso(liquidation),
                "positionEntry":null,"reasonCode":"SESSION_ALLOWED","evaluated":true}});
        if let Some(fixed) = &policy.fixed {
            result["metrics"]["fixedSession"] = fixed.clone();
            result["metrics"]["calendarSource"] = json!("user_fixed_session_clock");
        }
        Ok(result)
    }
}

impl Policy {
    fn at(&self, time: i64) -> Option<usize> {
        let index = self.sessions.partition_point(|session| session.open <= time).checked_sub(1)?;
        (time < self.sessions[index].close).then_some(index)
    }

    pub(super) fn entry_allowed(&self, time: i64, at_close: bool) -> bool {
        let time = time * MICROS;
        let Some(index) = self.at(time) else { return false };
        let session = &self.sessions[index];
        if !session.is_matching(time) { return false; }
        let at = time + if at_close { self.width * MICROS } else { 0 };
        (!at_close || session.observes_bar(time, at)) && at < session.close.saturating_sub(self.entry_offset) && session.is_matching(at)
    }

    pub(super) fn permits_pending_entry(&self, submitted: i64, now: i64) -> bool {
        self.at(submitted * MICROS) == self.at(now * MICROS) && self.entry_allowed(submitted, false) && self.entry_allowed(now, false)
    }

    pub(super) fn liquidation(&self, bar: Bar, entered: i64) -> Result<Option<Liquidation<'_>>> {
        let entered = entered * MICROS;
        let session = self.at(entered).map(|index| &self.sessions[index])
            .ok_or_else(|| invalid("POSITION_SESSION_MISSING"))?;
        let start = bar.start * MICROS;
        let end = bar.end * MICROS;
        if (session.open..session.close).contains(&start) && !session.observes_bar(start, end.min(session.close)) {
            return Err(invalid("SESSION_BAR_INVALID"));
        }
        let cutoff = session.close.saturating_sub(self.close_offset);
        if cutoff < session.open { return Err(invalid("SESSION_CUTOFF_INVALID")); }
        if end < cutoff || self.deadline_open && start < cutoff { return Ok(None); }
        if start > cutoff || start >= session.close && !self.deadline_open { return Err(invalid("SESSION_LIQUIDATION_MISSED")); }
        if self.deadline_close && end != cutoff { return Err(invalid("SESSION_LIQUIDATION_MISSED")); }
        let opening = self.deadline_open || end != cutoff;
        let time = if opening { start } else { cutoff };
        if time < entered || time < session.open { return Err(invalid("SESSION_LIQUIDATION_PRICE_UNAVAILABLE")); }
        Ok(Some(Liquidation { session, time: time / MICROS, price: if opening { bar.open } else { bar.close }, opening, cutoff, rule:self.rule }))
    }

    pub(super) fn assert_complete(&self, entered: i64, requested_end: i64) -> Result<()> {
        let session = self.at(entered * MICROS).map(|index| &self.sessions[index])
            .ok_or_else(|| invalid("POSITION_SESSION_MISSING"))?;
        if requested_end * MICROS >= session.close.saturating_sub(self.close_offset) {
            return Err(invalid("SESSION_LIQUIDATION_MISSED"));
        }
        Ok(())
    }
}
