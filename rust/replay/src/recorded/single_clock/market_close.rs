use std::collections::BTreeMap;

use chrono::{DateTime, FixedOffset, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid};

const DAY: i64 = 86_400;
const MICROS: i64 = 1_000_000;

pub(in crate::recorded) type Rules = BTreeMap<String, Policy>;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Policy {
    timezone: String,
    symbol: String,
    market_close_time: String,
    market_reopen_time: Option<String>,
    no_entry_before_close_minutes: f64,
    force_close_before_close_minutes: f64,
    force_close_position: bool,
    offsets: Vec<(i64, i32)>,
    close_second: i64,
    reopen_second: Option<i64>,
    entry_lead: i64,
    force_lead: i64,
}

struct State {
    local: DateTime<FixedOffset>,
    close: i64,
    reopen: Option<i64>,
    no_entry: i64,
    force_close_at: i64,
    closed: bool,
    blocks_entry: bool,
    force_close: bool,
}

impl Policy {
    pub(super) fn validate(&self, symbol: &str) -> Result<()> {
        if self.symbol != symbol || self.offsets.is_empty() || self.entry_lead < 0 || self.force_lead < 0
            || !(0..DAY).contains(&self.close_second) || self.reopen_second.is_some_and(|sec| !(0..DAY).contains(&sec))
            || self.offsets.windows(2).any(|rows|rows[0].0 >= rows[1].0)
            || self.offsets.iter().any(|&(_,offset)|FixedOffset::east_opt(offset).is_none()) {
            return Err(invalid("invalid frozen market close protection clock"));
        }
        Ok(())
    }

    fn state(&self, timestamp: i64) -> Option<State> {
        let index = self.offsets.partition_point(|&(effective, _)| effective <= timestamp).checked_sub(1)?;
        let offset = FixedOffset::east_opt(self.offsets[index].1)?;
        let local = DateTime::<Utc>::from_timestamp(timestamp, 0)?.with_timezone(&offset);
        let wall = timestamp + i64::from(offset.local_minus_utc());
        let midnight = wall.div_euclid(DAY) * DAY;
        let mut close = midnight + self.close_second;
        let mut reopen = self.reopen_second.map(|second| midnight + second + (if second <= self.close_second { DAY } else { 0 }));
        if wall > close && reopen.is_none_or(|reopen| wall >= reopen) {
            close += DAY;
            reopen = reopen.map(|time| time + DAY);
        }
        let closed = reopen.is_some_and(|reopen| close <= wall && wall < reopen);
        let close = close * MICROS;
        let no_entry = close.checked_sub(self.entry_lead)?;
        let force_close_at = close.checked_sub(self.force_lead)?;
        Some(State {
            local, close, reopen: reopen.map(|time|time * MICROS), no_entry, force_close_at, closed,
            blocks_entry: closed || no_entry <= wall * MICROS,
            force_close: self.force_close_position && (closed || force_close_at <= wall * MICROS),
        })
    }

    fn local_iso(&self, wall: i64) -> Result<String> {
        // ZoneInfo's default fold uses the former offset in both gaps and repeated hours.
        let index = self.offsets.windows(2).position(|rows| {
            let switch = rows[1].0 + i64::from(rows[0].1.max(rows[1].1));
            wall < switch * MICROS
        }).unwrap_or(self.offsets.len() - 1);
        let offset = self.offsets[index].1;
        let time = DateTime::<Utc>::from_timestamp_micros(wall - i64::from(offset) * MICROS)
            .ok_or_else(||invalid("invalid market close protection timestamp"))?;
        Ok(time.with_timezone(&FixedOffset::east_opt(offset).expect("validated UTC offset"))
            .to_rfc3339_opts(if wall % MICROS == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros }, false))
    }

    pub(super) fn disposition(&self, time: i64, scope: &str) -> Option<bool> {
        self.state(time).map(|state| if scope == "position" { state.force_close } else { state.blocks_entry })
    }

    pub(super) fn evidence(&self, id: &str, scope: &str, time: i64) -> Result<Value> {
        let state = self.state(time).ok_or_else(|| invalid("market close protection clock outside frozen range"))?;
        let position = scope == "position";
        let blocked = if position { state.force_close } else { state.blocks_entry };
        let reason = match (position, blocked) {
            (true, true) => "position must be flattened before market close",
            (true, false) => "market close force-close window has not started",
            (false, true) => "new entries are blocked before market close",
            (false, false) => "market close no-entry window has not started",
        };
        let mut result = json!({
            "ruleId": id, "type": "market_close_protection", "scope": scope,
            "decision": if blocked {"block"} else {"allow"}, "reason": reason,
            "metrics":{
                "timestamp": super::super::account::utc_clock(time),
                "localTimestamp": state.local.to_rfc3339_opts(SecondsFormat::Secs, false),
                "timezone": self.timezone, "symbol":self.symbol,
                "marketCloseTime":self.market_close_time, "marketReopenTime":self.market_reopen_time,
                "marketCloseAt":self.local_iso(state.close)?, "marketReopenAt":state.reopen.map(|time|self.local_iso(time)).transpose()?,
                "noEntryCutoff":self.local_iso(state.no_entry)?, "forceCloseCutoff":self.local_iso(state.force_close_at)?,
                "inClosedWindow":state.closed, "noEntryBeforeCloseMinutes":self.no_entry_before_close_minutes,
                "forceCloseBeforeCloseMinutes":self.force_close_before_close_minutes,
                "forceClosePosition":self.force_close_position,
            },
        });
        if position { result["action"] = json!(blocked.then_some("flatten")); }
        Ok(result)
    }
}
