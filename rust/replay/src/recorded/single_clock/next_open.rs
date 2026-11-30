use chrono::DateTime;
use std::collections::BTreeSet;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

#[derive(Clone, Copy, PartialEq)]
pub(super) struct Clock {
    pub(super) epoch: f64,
    pub(super) exact: bool,
}

pub(super) enum Schedule {
    Observed,
    Calendar(Calendar),
}

pub(super) struct Calendar {
    id: String,
    hash: String,
    lower: f64,
    upper: f64,
    closures: Vec<(f64, f64, String)>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Scheduled {
    schema_version: String,
    schedule_id: String,
    start_time: String,
    end_time: String,
    symbols: Vec<String>,
    closures: Vec<Closure>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Closure {
    symbol: String,
    start_time: String,
    end_time: String,
    evidence_ref: String,
}

fn epoch(clock: &str) -> Result<f64> {
    let time = DateTime::parse_from_rfc3339(clock)?;
    Ok(time.timestamp() as f64 + f64::from(time.timestamp_subsec_micros()) / 1_000_000.0)
}

impl Schedule {
    pub(super) fn compile(value: &Value, requested: &Value, symbol: &str) -> Result<Option<Self>> {
        if value.is_null() { return Ok(None); }
        if value == &json!({"schemaVersion":"strategy-next-observed-open.v1"}) { return Ok(Some(Self::Observed)); }
        let parsed: Scheduled = serde_json::from_value(value.clone())?;
        let lower = epoch(&parsed.start_time)?;
        let upper = epoch(&parsed.end_time)?;
        let start = epoch(requested["startTime"].as_str().ok_or_else(||invalid("missing historical start clock"))?)?;
        let end = epoch(requested["endTime"].as_str().ok_or_else(||invalid("missing historical end clock"))?)?;
        if parsed.schema_version != "strategy-next-open-schedule.v1" || parsed.schedule_id.is_empty()
            || parsed.closures.len() > 20_000 || !parsed.symbols.iter().any(|asset|asset == symbol)
            || parsed.symbols.iter().collect::<BTreeSet<_>>().len() != parsed.symbols.len()
            || !(lower <= start && start < end && end <= upper) {
            return Err(invalid("replay window is outside frozen next-open schedule scope"));
        }
        let mut prior_close = std::collections::BTreeMap::new();
        let mut closures = Vec::new();
        for row in parsed.closures {
            let open = epoch(&row.start_time)?;
            let close = epoch(&row.end_time)?;
            if row.evidence_ref.is_empty() || !parsed.symbols.contains(&row.symbol)
                || !(lower <= open && open < close && close <= upper)
                || prior_close.insert(row.symbol.clone(),close).is_some_and(|previous| open <= previous) {
                return Err(invalid("next-open closures must be sorted, disjoint and in scope"));
            }
            if row.symbol == symbol { closures.push((open,close,row.evidence_ref)); }
        }
        let hash = format!("{:x}", Sha256::digest(super::lifecycle::ascii_json(&value.to_string()).as_bytes()));
        Ok(Some(Self::Calendar(Calendar {id:parsed.schedule_id,hash,lower,upper,closures})))
    }

    pub(super) fn bind(&self, row: &mut Value, clock: &mut Option<Clock>, created: i64) -> Result<Option<Value>> {
        if clock.is_some_and(|next| next.epoch < created as f64) {
            return Err(invalid("exact_next_bar_open_clock_invalid"));
        }
        match self {
            Self::Observed => {
                if row["metadata"].get("dailyExecutionClock").is_some() || row["metadata"].get("nextOpenScheduleBinding").is_some() {
                    return Err(invalid("observed next-open cannot override a bound calendar/daily clock"));
                }
                if clock.is_some_and(|next| !next.exact) { return Ok(None); }
                let expected = clock.map_or_else(|| {
                    row["metadata"]["expectedNextBarOpenEpoch"] = json!(created as f64);
                    created as f64
                }, |next|next.epoch);
                row["metadata"]["nextBarOpenContract"] = json!("next_observed_open.v1");
                row["metadata"]["nextOpenRevision"] = json!({
                    "from":if clock.is_some() {"exact_next_open.v1"} else {"legacy_next_bar_open"},
                    "to":"next_observed_open.v1",
                });
                *clock = Some(Clock {epoch:expected,exact:false});
                Ok(None)
            }
            Self::Calendar(calendar) => {
                let Some(next) = clock.as_mut() else { return Ok(None); };
                let expected = next.epoch;
                if !next.exact { return Err(invalid("exact schedule cannot override an observed next-open revision")); }
                if !(calendar.lower..calendar.upper).contains(&expected) {
                    return Err(invalid("next-open clock is outside frozen schedule scope"));
                }
                if row["metadata"].get("nextOpenScheduleBinding").is_some() {
                    return Err(invalid("next-open schedule is already bound"));
                }
                let nearest = calendar.closures.partition_point(|(start, _, _)|*start <= expected).checked_sub(1)
                    .map(|index| &calendar.closures[index]);
                let evidence = if let Some(&(start,end,ref reference)) = nearest.filter(|(_,end,_)|expected < *end) {
                    if start != expected { return Err(invalid("next-open clock is inside scheduled closure")); }
                    next.epoch = end;
                    Some(reference)
                } else { None };
                let binding = json!({"scheduleId":calendar.id,"scheduleHash":calendar.hash,"originalExpectedEpoch":expected,
                    "resolvedExpectedEpoch":next.epoch,"evidenceRef":evidence});
                row["metadata"]["expectedNextBarOpenEpoch"] = json!(next.epoch);
                row["metadata"]["nextOpenScheduleBinding"] = binding.clone();
                Ok(Some(binding))
            }
        }
    }
}
