use chrono::DateTime;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

use super::{Bar, source_score::clock};
use super::super::account::utc_clock;

pub(super) struct Calendar {
    hash: String,
    score_hash: String,
    timezone: chrono_tz::Tz,
    zone_name: String,
    lower: i64,
    upper: i64,
    score_start: i64,
    score_end: i64,
    days: Vec<Value>,
    boundary: Option<Value>,
    last: Option<(i64, i64, f64)>,
}

impl Calendar {
    pub(super) fn compile(packet: &Value, expected_hash: &str, score_hash: &str, score_window: (i64, i64),
                          authorized_window: (i64, i64), dataset: &str) -> Result<Self> {
        let hash = format!("{:x}",Sha256::digest(packet.to_string()));
        if hash != expected_hash || packet["schemaVersion"] != "source-score-calendar.v2"
            || packet["coverageBasis"] != "OBSERVED_TIMESTAMPS" || packet["observationStatus"] != "DEFERRED_TO_REPLAY"
            || packet["datasetKey"] != dataset
        {
            return Err(invalid("source_observed_calendar_binding_mismatch"));
        }
        if ["sessions", "coverage", "expectedBars", "coverageComplete"].into_iter().any(|field| packet.get(field).is_some()) {
            return Err(invalid("source_observed_calendar_requires_selection_only"));
        }
        let zone_name = packet["timezone"].as_str().ok_or_else(||invalid("missing source calendar timezone"))?.to_owned();
        let timezone = zone_name.parse().map_err(|_|invalid("invalid source calendar timezone"))?;
        let (lower, upper) = (clock(&packet["window"]["startTime"])?, clock(&packet["window"]["endTime"])?);
        let (score_start, score_end) = score_window;
        if !(authorized_window.0 <= lower && lower <= score_start && score_end <= upper && upper <= authorized_window.1) {
            return Err(invalid("source_calendar_outside_authorized_read"));
        }
        Ok(Self {hash,score_hash:score_hash.to_owned(),timezone,zone_name,lower,upper,score_start,score_end,
            days:Vec::new(),boundary:None,last:None})
    }

    pub(super) fn assert_gap(&self, start: i64, end: i64) -> Result<()> {
        if self.last.is_none_or(|(_, close, _)|close!=start) || start < self.lower || end < start || end > self.upper.min(self.score_end) {
            return Err(invalid("source_observed_gap_not_at_replay_frontier"));
        }
        Ok(())
    }

    pub(super) fn observe(&mut self, bar: Bar, equity: f64) -> Result<()> {
        let opened = utc_clock(bar.start);
        let closed = utc_clock(bar.end);
        if self.boundary.is_none() && bar.start >= self.score_start {
            self.boundary = Some(json!({"firstScoredOpen":opened,"previousClose":self.last.map(|(_,close,_)|utc_clock(close))}));
        }
        let date = DateTime::from_timestamp(bar.start, 0).expect("validated score timestamp")
            .with_timezone(&self.timezone).date_naive().to_string();
        if self.days.last().and_then(|day|day["date"].as_str()).is_some_and(|prior|prior > date.as_str()) {
            return Err(invalid("source_observed_day_order"));
        }
        if self.days.last().is_none_or(|day|day["date"] != date) {
            self.days.push(json!({"date":date,"firstOpen":opened,"firstClose":closed,"observedBarCount":0}));
        }
        let row = self.days.last_mut().expect("observed source day");
        row["lastOpen"] = json!(opened);
        row["lastClose"] = json!(closed);
        row["equity"] = json!(equity);
        row["observedBarCount"] = json!(row["observedBarCount"].as_u64().expect("observed source bar count") + 1);
        self.last = Some((bar.start, bar.end, equity));
        Ok(())
    }

    pub(super) fn finish(self) -> Result<Value> {
        let (last_open, last_close, equity) = self.last.ok_or_else(||invalid("source_calendar_no_observations"))?;
        let mut observations = Vec::new();
        let mut returns = Vec::new();
        let mut partial = Vec::new();
        let mut nonpositive = None;
        let mut previous: Option<(i64, &Value)> = None;
        for day in &self.days {
            let (first, close) = (clock(&day["firstOpen"])?, clock(&day["lastClose"])?);
            if close < self.score_start || first >= self.score_end { continue; }
            let value = day["equity"].as_f64().expect("observed source equity");
            observations.push(json!({"sessionId":day["date"],"date":day["date"],"closeTime":day["lastClose"],
                "equity":value,"firstBarTime":day["firstOpen"],"lastBarTime":day["lastOpen"],"observedBarCount":day["observedBarCount"],
                "expectedBarCount":null,"complete":null,"fullSessionInsideScore":null,
                "fullObservedRangeInsideScore":self.score_start<=first && close<=self.score_end}));
            if nonpositive.is_none() && value <= 0.0 {
                nonpositive = Some(json!({"sessionId":day["date"],"date":day["date"],"closeTime":day["lastClose"],"equity":value,
                    "previousCloseTime":previous.map(|(_,prior)|&prior["lastClose"]),"startEquity":previous.map(|(_,prior)|&prior["equity"])}));
            }
            if let Some((_, prior)) = previous.filter(|(closed,_)| *closed >= self.score_start) {
                if nonpositive.is_none() {
                    let start = prior["equity"].as_f64().expect("prior source equity");
                    returns.push(json!({"sessionId":day["date"],"date":day["date"],"previousCloseTime":prior["lastClose"],
                        "closeTime":day["lastClose"],"startEquity":start,"equity":value,"pnl":value-start,"return":value/start-1.0,
                        "complete":null,"observationBasis":"CONSECUTIVE_OBSERVED_DAY_LAST_CLOSES"}));
                }
            } else {
                partial.push(json!({"sessionId":day["date"],"reason":"NO_IN_WINDOW_PREVIOUS_OBSERVED_CLOSE"}));
            }
            previous = Some((close, day));
        }
        let mut evidence = json!({"schemaVersion":"source-session-evidence.v2","sourceContractHash":self.score_hash,
            "calendarHash":self.hash,"timezone":self.zone_name,"session":"OBSERVED_LOCAL_DAY",
            "scoreStart":utc_clock(self.score_start),"scoreEndExclusive":utc_clock(self.score_end),"status":"OBSERVED",
            "coverageBasis":"OBSERVED_TIMESTAMPS","coverageComplete":null,"missingSessions":null,
            "sessionObservations":observations,"sessionReturnObservations":if nonpositive.is_some() {vec![]} else {returns},
            "partialObservations":partial,"lastObservedAt":utc_clock(last_close),"lastEquity":equity,
            "completeCalendarIdentity":null,"observationOnly":true,"checkpoint":{
                "schemaVersion":"source-score-calendar-state.v2","sourceContractHash":self.score_hash,"calendarHash":self.hash,
                "days":self.days,"scoreBoundary":self.boundary,"lastOpen":utc_clock(last_open),"lastClose":utc_clock(last_close),"lastEquity":equity}});
        if let Some(nonpositive) = nonpositive { evidence["nonpositiveEquity"] = nonpositive; }
        Ok(evidence)
    }
}
