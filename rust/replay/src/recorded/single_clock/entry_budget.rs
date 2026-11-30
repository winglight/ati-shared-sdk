use std::collections::BTreeMap;

use chrono::DateTime;
use serde::Deserialize;
use serde_json::Value;

use crate::{Result, invalid};

use super::next_open::Clock;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct DayCalendars {
    daily: Option<Grouping>,
    session: Option<Grouping>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grouping {
    timezone: String,
    bounds: Vec<(i64, i64)>,
}

pub(super) struct Policy {
    day: Option<Limit>,
    day_timezone: Option<String>,
    session: Option<Limit>,
}

struct Limit {
    max: u64,
    calendar: Calendar,
}

enum Calendar {
    Grouped(Vec<(i64, i64)>),
    Matching(Vec<Session>),
}

struct Session {
    open: f64,
    intervals: Vec<(f64, f64)>,
}

pub(super) const DAY_REASON: &str = "strategy_filled_entry_count_limit";
pub(super) const SESSION_REASON: &str = "strategy_session_entry_limit";

#[derive(Default)]
pub(super) struct Ledger<'a> {
    policy: Option<&'a Policy>,
    days: BTreeMap<usize, u64>,
    sessions: BTreeMap<usize, u64>,
}

pub(super) struct Admission {
    pub(super) day: Option<u64>,
    pub(super) session: Option<u64>,
}

fn clock(value: &Value) -> Result<f64> {
    let value = value.as_str().ok_or_else(|| invalid("missing source entry calendar clock"))?;
    let time = DateTime::parse_from_rfc3339(value)?;
    Ok(time.timestamp_micros() as f64 / 1_000_000.0)
}

impl Calendar {
    fn grouping(grouping: Option<&Grouping>, timezone: &Value, start: f64, end: f64) -> Result<Self> {
        let grouping = grouping.filter(|row| timezone == &row.timezone).ok_or_else(|| invalid("missing source entry calendar"))?;
        let starts = &grouping.bounds;
        if !starts.first().is_some_and(|(time, _)| *time as f64 <= start)
            || !starts.last().is_some_and(|(time, _)| *time as f64 > end)
            || starts.windows(2).any(|pair| pair[0].0 >= pair[1].0) {
            return Err(invalid("invalid source entry grouping bounds"));
        }
        Ok(Self::Grouped(starts.clone()))
    }

    fn matching(policy: &Value) -> Result<Self> {
        let sessions = policy["sessions"].as_array().filter(|rows| !rows.is_empty())
            .ok_or_else(|| invalid("missing audited matching sessions"))?;
        let mut parsed = Vec::with_capacity(sessions.len());
        let mut previous_close = f64::NEG_INFINITY;
        for row in sessions {
            let open = clock(&row["sessionOpen"])?;
            let close = clock(&row["sessionClose"])?;
            let mut intervals = Vec::new();
            for interval in row["matchingIntervals"].as_array().ok_or_else(|| invalid("missing matching intervals"))? {
                let start = clock(&interval["startTime"])?;
                let end = clock(&interval["endTime"])?;
                if start >= end || intervals.last().is_some_and(|&(_, prior)| prior >= start) {
                    return Err(invalid("invalid matching intervals for source entry count"));
                }
                intervals.push((start, end));
            }
            if open < previous_close || open >= close || intervals.first().map(|range| range.0) != Some(open)
                || intervals.last().map(|range| range.1) != Some(close) {
                return Err(invalid("invalid matching session for source entry count"));
            }
            previous_close = close;
            parsed.push(Session { open, intervals });
        }
        Ok(Self::Matching(parsed))
    }

    fn key(&self, at: f64) -> Result<Option<usize>> {
        match self {
            Self::Grouped(starts) => {
                let next = starts.partition_point(|&(start, _)| start as f64 <= at);
                if next == 0 || next == starts.len() { return Err(invalid("source entry clock outside frozen grouping")); }
                Ok(Some(next - 1))
            }
            Self::Matching(sessions) => {
                let index = sessions.partition_point(|session| session.open <= at).checked_sub(1)
                    .ok_or_else(|| invalid("source_session_clock_outside_calendar"))?;
                if index == sessions.len() - 1 && at > sessions[index].intervals.last().expect("validated interval").1 {
                    return Err(invalid("source_session_clock_outside_calendar"));
                }
                Ok(sessions[index].intervals.iter().any(|&(start,end)| start <= at && at < end).then_some(index))
            }
        }
    }
}

impl Policy {
    pub(super) fn compile(request: &Value, calendars: Option<&DayCalendars>) -> Result<Option<Self>> {
        let daily = &request["execution"]["strategyEntryCountLimit"];
        let session = &request["execution"]["strategySessionEntryLimit"];
        if daily.is_null() && session.is_null() { return Ok(None); }
        let start = clock(&request["startTime"])?;
        let end = clock(&request["endTime"])?;
        let positive = |value: &Value| value.as_u64().filter(|&n| n > 0).ok_or_else(||invalid("invalid source entry limit"));
        let day = if daily.is_null() { None } else {
            if daily["schemaVersion"] != "strategy-entry-count-limit.v1" { return Err(invalid("unsupported source daily entry limit")); }
            let calendar = Calendar::grouping(calendars.and_then(|row|row.daily.as_ref()), &daily["timezone"], start, end)?;
            Some(Limit { calendar, max: positive(&daily["maxFilledEntriesPerTradingDay"])? })
        };
        let session = if session.is_null() { None } else {
            let calendar = match session["schemaVersion"].as_str() {
                Some("strategy-session-entry-limit.v1") => Calendar::matching(session)?,
                Some("strategy-session-entry-limit.v2") if session["sessionStartTime"] == "17:00" && session["timezone"] == "America/Chicago" =>
                    Calendar::grouping(calendars.and_then(|row|row.session.as_ref()), &session["timezone"], start, end)?,
                _ => return Err(invalid("unsupported source session entry limit")),
            };
            Some(Limit { calendar, max: positive(&session["maxFilledEntriesPerSession"])? })
        };
        Ok(Some(Self {day, day_timezone: daily["timezone"].as_str().map(str::to_owned), session}))
    }
}

impl<'a> Ledger<'a> {
    pub(super) fn bind(policy: Option<&'a Policy>) -> Self { Self { policy, ..Self::default() } }

    pub(super) fn admission(&self, next: Option<Clock>, close: Option<i64>, pending: usize) -> Result<Admission> {
        let mut decision = Admission { day: None, session: None };
        let Some(policy) = self.policy else { return Ok(decision); };
        if close.is_none() && next.is_some_and(|next| !next.exact) { return Ok(decision); }
        let exact = close.map(|time| time as f64).or_else(||next.map(|clock|clock.epoch));
        if let Some(limit) = &policy.day {
            let at = exact.ok_or_else(|| invalid("strategy entry count requires exact_next_open.v1 for next-open execution"))?;
            if !has_capacity(limit, &self.days, at, pending)? { decision.day = Some(limit.max); }
        }
        if let Some(limit) = &policy.session {
            let at = exact.ok_or_else(|| invalid("source session entry count requires a next-open clock"))?;
            if !has_capacity(limit, &self.sessions, at, pending)? { decision.session = Some(limit.max); }
        }
        Ok(decision)
    }

    pub(super) fn opening_block(&self, next: Option<Clock>, time: i64, pending: usize) -> Result<Option<&'static str>> {
        let Some(policy) = self.policy else { return Ok(None); };
        if let Some(limit) = &policy.day && next.is_some_and(|next| !next.exact)
            && !has_capacity(limit, &self.days, time as f64, pending)? { return Ok(Some(DAY_REASON)); }
        if let Some(limit) = &policy.session && !has_capacity(limit, &self.sessions, time as f64, pending)? {
            return Ok(Some(SESSION_REASON));
        }
        Ok(None)
    }

    pub(super) fn fill_day(&self, time: i64) -> Result<(i64, &str)> {
        let Some(policy) = self.policy else { return Ok((time.div_euclid(86_400), "UTC")); };
        let Some(limit) = &policy.day else { return Ok((time.div_euclid(86_400), "UTC")); };
        let Calendar::Grouped(bounds) = &limit.calendar else { unreachable!("daily grouping is validated"); };
        let index = limit.calendar.key(time as f64)?.expect("a day covers each valid timestamp");
        Ok((bounds[index].1, policy.day_timezone.as_deref().expect("validated day timezone")))
    }

    pub(super) fn fill(&mut self, time: i64) -> Result<()> {
        let Some(policy) = self.policy else { return Ok(()); };
        for (limit, fills) in [(&policy.day, &mut self.days), (&policy.session, &mut self.sessions)] {
            if let Some(limit) = limit {
                let key = limit.calendar.key(time as f64)?.ok_or_else(||invalid("source entry filled outside matching interval"))?;
                *fills.entry(key).or_default() += 1;
            }
        }
        Ok(())
    }
}

fn has_capacity(limit: &Limit, fills: &BTreeMap<usize, u64>, at: f64, pending: usize) -> Result<bool> {
    Ok(limit.calendar.key(at)?.is_some_and(|key| fills.get(&key).copied().unwrap_or_default() + (pending as u64) < limit.max))
}
