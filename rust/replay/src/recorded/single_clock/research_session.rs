use chrono::{DateTime, NaiveDate, SecondsFormat, Utc};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid};

use super::Bar;
use super::super::studio::DayEquity;

const VERSION: &str = "research-session-equity.v1";
const OVERNIGHT_VERSION: &str = "research-session-equity.v3";
const COVERAGE_VERSION: &str = "research-session-equity.v2";
const OBSERVED_VERSION: &str = "research-session-equity.observed-bar-days.v1";
const OBSERVED_BASIS: &str = "OBSERVED_PRIMARY_BAR_LOCAL_DATES";
const MATCHING_GRID: &str = "session-matching-interval-grid.v1";

fn clock(value: &Value) -> Result<i64> {
    let stamp = value.as_str().ok_or_else(|| invalid("session equity requires timezone-aware timestamps"))?;
    let instant = DateTime::parse_from_rfc3339(&stamp.replacen(' ', "T", 1))?;
    if instant.timestamp_subsec_nanos() != 0 {
        return Err(invalid("session equity research clock requires whole seconds"));
    }
    Ok(instant.timestamp())
}

// Project only the request bounds exactly as historical::verify_window_epoch.
// Session intervals and executions still require exact whole seconds.
fn window_bound(value: &Value, lower: bool) -> Result<(i64, String)> {
    let raw = value.as_str().ok_or_else(|| invalid("missing research window timestamp"))?;
    let instant = DateTime::parse_from_rfc3339(raw)?.with_timezone(&Utc);
    let epoch = instant.timestamp() + i64::from(lower && instant.timestamp_subsec_nanos() != 0);
    Ok((epoch, instant.to_rfc3339_opts(SecondsFormat::AutoSi, true)))
}

fn text(epoch: i64) -> String {
    DateTime::<Utc>::from_timestamp(epoch, 0).expect("validated research session clock")
        .to_rfc3339_opts(SecondsFormat::Secs, true)
}

fn same(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-8
}

fn coverage_policy() -> Value {
    json!({"schemaVersion":"research-bar-coverage-policy.v1","maxMissingBarRatio":0.005,
        "denominator":"expected_session_bars","missingBarAction":"skip"})
}

fn coverage(expected: usize, observed: usize) -> Value {
    let missing = expected - observed;
    json!({"schemaVersion":"research-bar-coverage.v1","expectedBars":expected,"observedBars":observed,
        "missingBars":missing,"duplicateBars":0,"offGridBars":0,"missingRatio":missing as f64 / expected as f64,
        "missingTolerance":0.005,"coverageComplete":expected>0 && missing<=expected/200})
}

struct Session {
    date: NaiveDate,
    query_start: i64,
    open: i64,
    close: i64,
    intervals: Vec<(i64,i64)>,
}

impl Session {
    fn read(row: &Value) -> Result<Self> {
        let date = row["date"].as_str().ok_or_else(||invalid("missing frozen research session date"))?;
        let parsed = NaiveDate::parse_from_str(date, "%Y-%m-%d")?;
        if parsed.to_string() != date { return Err(invalid("invalid frozen research session date")); }
        let session = Self {
            date:parsed, query_start:clock(&row["startTime"])?,
            open:clock(&row["sessionOpen"])?, close:clock(&row["sessionClose"])?,
            intervals:Vec::new(),
        };
        if session.open >= session.close || session.query_start > session.open || session.close != clock(&row["endTime"])? {
            return Err(invalid("invalid frozen research session bounds"));
        }
        let mut intervals: Vec<(i64,i64)> = Vec::new();
        if let Some(rows) = row.get("matchingIntervals") {
            let rows = rows.as_array().filter(|rows|!rows.is_empty())
                .ok_or_else(||invalid("invalid frozen research matching intervals"))?;
            for row in rows {
                let (open,close) = (clock(&row["startTime"])?,clock(&row["endTime"])?);
                if open < session.open || close > session.close || open >= close
                    || intervals.last().is_some_and(|(_, prior)|*prior > open) {
                    return Err(invalid("invalid frozen research matching interval"));
                }
                if let Some((_,prior)) = intervals.last_mut().filter(|(_,prior)|*prior==open) {
                    *prior = close;
                } else {
                    intervals.push((open,close));
                }
            }
            if intervals.first().map(|(open,_)|*open) != Some(session.open)
                || intervals.last().map(|(_,close)|*close) != Some(session.close) {
                return Err(invalid("matching intervals do not span the frozen research session"));
            }
        }
        if intervals.is_empty() { intervals.push((session.open,session.close)); }
        Ok(Self {intervals,..session})
    }

    fn expected_starts(&self, width: i64) -> impl Iterator<Item = i64> + '_ {
        self.intervals.iter().flat_map(move |&(start,end)|(start..end).step_by(width as usize))
    }

    fn missing_ranges(&self, width: i64, observed: &[i64]) -> Vec<Value> {
        let mut ranges: Vec<(i64,i64,usize)> = Vec::new();
        for start in self.expected_starts(width).filter(|start|observed.binary_search(start).is_err()) {
            let end = (start + width).min(self.close);
            if let Some((_,closing,count)) = ranges.last_mut().filter(|(_,closing,_)|*closing==start) {
                *closing=end;
                *count+=1;
            } else {
                ranges.push((start,end,1));
            }
        }
        ranges.into_iter().map(|(start,end,count)|json!({"startTime":text(start),"endTime":text(end),"missingBars":count})).collect()
    }

    fn manifest(&self) -> Value {
        let mut row = json!({"date":self.date.to_string(),"startTime":text(self.query_start),"endTime":text(self.close),
            "sessionOpen":text(self.open),"sessionClose":text(self.close)});
        if self.intervals.len() > 1 {
            row["matchingIntervals"] = json!(self.intervals.iter().map(|&(start,end)|
                json!({"startTime":text(start),"endTime":text(end)})).collect::<Vec<_>>());
        }
        row
    }
}

pub(super) struct Plan {
    rows: Vec<Session>,
    window: Value,
    pub(super) end: i64,
    width: i64,
    digest: String,
    initial_cash: f64,
    timeframe: String,
    coverage: bool,
    observed_timezone: Option<String>,
    pub(super) overnight: bool,
}

impl Plan {
    pub(super) fn compile(request: &Value, risk: Option<&Value>, width: i64, initial_cash: f64) -> Result<Option<Self>> {
        let execution = &request["execution"];
        let Some(raw) = execution.get("researchSessionWindows").filter(|value|!value.is_null()) else { return Ok(None); };
        if width >= 86_400 {
            return Err(invalid("unsupported research session equity evidence mode"));
        }
        let no_overnight = risk.filter(|spec|spec["enabled"] != false).is_some_and(|spec|
            spec["rules"].as_object().into_iter().flat_map(|groups|groups.values())
                .filter_map(Value::as_array).flatten()
                .any(|rule|rule["type"] == "no_overnight_positions" && rule["enabled"] != false));
        let overnight = execution["hardLimits"]["overnightAllowed"] == true
            && execution["strategySessionClose"].is_null() && !no_overnight;
        let coverage = !execution["researchBarCoveragePolicy"].is_null();
        if coverage && execution["researchBarCoveragePolicy"] != coverage_policy() {
            return Err(invalid("unsupported research bar coverage policy"));
        }
        let timeframe = request["timeframe"].as_str().ok_or_else(||invalid("missing research session timeframe"))?.to_owned();
        let (start, start_time) = window_bound(&request["startTime"], true)?;
        let (end, end_time) = window_bound(&request["endTime"], false)?;
        let window = json!({"startTime":start_time,"endTime":end_time});
        let raw = raw.as_array().ok_or_else(||invalid("invalid frozen research session calendar"))?;
        let observed = !raw.is_empty() && raw.iter().all(|row| row["observationBasis"] == OBSERVED_BASIS);
        let observed_timezone = if observed {
            let policy = &execution["researchObservedBarPolicy"];
            let timezone = policy["timezone"].as_str().filter(|zone| zone.parse::<chrono_tz::Tz>().is_ok())
                .ok_or_else(|| invalid("observed bar days require an owned execution policy"))?;
            if policy["schemaVersion"] != "research-observed-bar-days.v1"
                || raw.iter().any(|row| row["accountingTimezone"] != timezone) || overnight || coverage
            {
                return Err(invalid("observed bar days require explicit intraday flat accounting without calendar coverage"));
            }
            Some(timezone.to_owned())
        } else {
            None
        };
        let rows = raw.iter().map(Session::read).collect::<Result<Vec<_>>>()?;
        if rows.windows(2).any(|pair|pair[0].close>pair[1].open || pair[0].date>=pair[1].date) {
            return Err(invalid("overlapping or unordered research sessions"));
        }
        let rows: Vec<_> = rows.into_iter().filter(|session|start <= session.query_start && session.close <= end).collect();
        if rows.is_empty() { return Err(invalid("no complete frozen session is eligible for session equity")); }
        for session in &rows {
            if session.intervals.iter().any(|&(opened, closed)| (opened-session.open) % width != 0
                || closed != session.close && (closed-session.open) % width != 0) {
                return Err(invalid("invalid frozen research session grid"));
            }
        }
        let manifest: Vec<_> = rows.iter().map(Session::manifest).collect();
        let digest = format!("{:x}",Sha256::digest(serde_json::to_vec(&manifest)?));
        Ok(Some(Self {rows,window,end,width,digest,initial_cash,timeframe,coverage,observed_timezone,overnight}))
    }

    pub(super) fn terminal_close(&self) -> Option<i64> {
        self.overnight.then(||self.rows.last().expect("validated research calendar").close)
    }
}

pub(super) struct Observation {
    pub(super) equity: f64,
    pub(super) cash: f64,
    pub(super) exposed: bool,
    pub(super) terminal_start: Option<usize>,
}

#[derive(Default)]
struct SessionResult {
    count: usize,
    close: Option<(i64,f64,f64,bool)>,
    realized_cash: Option<f64>,
    starts: Vec<i64>,
}

pub(super) struct Book<'a> {
    plan: &'a Plan,
    results: Vec<SessionResult>,
    outside_count: usize,
    outside_first: Option<i64>,
    outside_last: Option<i64>,
    previous: f64,
    prior_index: Option<usize>,
    exposed: bool,
    realized: f64,
    trade_count: usize,
    trade_realizations: Vec<Value>,
}

impl<'a> Book<'a> {
    pub(super) fn new(plan: &'a Plan) -> Self {
        Self {plan,results:plan.rows.iter().map(|_|SessionResult::default()).collect(),
            outside_count:0,outside_first:None,outside_last:None,previous:plan.initial_cash,
            prior_index:None,exposed:false,realized:plan.initial_cash,trade_count:0,trade_realizations:Vec::new()}
    }

    pub(super) fn observe(&mut self, bar: Bar, mark: Observation, trades: &[Value]) -> Result<()> {
        let index = self.plan.rows.partition_point(|session|session.open <= bar.start).checked_sub(1)
            .filter(|&index|bar.start < bar.end && bar.end <= self.plan.rows[index].close);
        if !self.plan.overnight && self.exposed && self.prior_index != index {
            return Err(invalid("exposure carried outside an eligible frozen session"));
        }
        let first_open=self.plan.rows[0].open;
        let last_close=self.plan.rows.last().expect("validated research calendar").close;
        for (ordinal,trade) in trades.iter().enumerate() {
            let (entered,exited)=(clock(&trade["entryTime"])?,clock(&trade["exitTime"])?);
            let realized_index = if self.plan.overnight {
                if entered<first_open || entered>exited || exited<bar.start || exited>bar.end || bar.end>last_close {
                    return Err(invalid("trade outside frozen MTM economic window"));
                }
                let index=self.plan.rows.partition_point(|session|session.close<bar.end);
                self.trade_realizations.push(json!({"tradeIndex":self.trade_count,"sessionId":self.plan.rows[index].date.to_string(),
                    "barStart":text(bar.start),"barEnd":text(bar.end),
                    "terminalSettlement":mark.terminal_start.is_some_and(|start|ordinal>=start)}));
                index
            } else {
                let index=index.ok_or_else(||invalid("trade outside eligible frozen session equity window"))?;
                let session=&self.plan.rows[index];
                if entered<session.open || entered>=session.close || exited<entered || exited>session.close {
                    return Err(invalid("trade crosses or falls outside an eligible frozen session"));
                }
                index
            };
            self.realized += trade["pnl"].as_f64().ok_or_else(||invalid("missing session realization"))?;
            self.results[realized_index].realized_cash=Some(self.realized);
            self.trade_count+=1;
        }
        if self.plan.overnight && (!same(mark.cash,self.realized) || !mark.exposed && !same(mark.equity,mark.cash)) {
            return Err(invalid("cash does not reconcile to realized net trade PnL"));
        }
        if let Some(index)=index {
            let session=&self.plan.rows[index];
            if !session.intervals.iter().any(|&(opened,closed)|opened<=bar.start && bar.end<=closed)
                || (bar.start-session.open)%self.plan.width != 0
                || bar.end != (bar.start + self.plan.width).min(session.close) {
                return Err(invalid("off-grid or incomplete bar interval in frozen session equity"));
            }
            let result=&mut self.results[index];
            if !self.exposed && !mark.exposed && trades.is_empty() && !same(mark.equity,self.previous) {
                return Err(invalid("unexplained flat equity change in frozen session"));
            }
            result.count += 1;
            if self.plan.coverage {
                result.starts.push(bar.start);
            }
            if bar.end == session.close || self.plan.observed_timezone.is_some() {
                if result.close.replace((bar.end,mark.equity,mark.cash,!mark.exposed)).is_some()
                    && self.plan.observed_timezone.is_none() {
                    return Err(invalid("duplicate frozen session closing observation"));
                }
            }
        } else {
            if self.plan.coverage {
                let probe = self.plan.rows.partition_point(|session|session.close<=bar.start);
                if self.plan.rows.get(probe).is_some_and(|session|bar.end>session.open) {
                    return Err(invalid("off-grid bar interval overlaps a frozen session boundary"));
                }
            }
            let between=self.plan.overnight && first_open<=bar.start && bar.end<=last_close;
            if !between && (self.exposed || mark.exposed || !trades.is_empty() || !same(mark.equity,self.previous)) {
                return Err(invalid("nonzero equity change or exposure outside eligible frozen session equity window"));
            }
            self.outside_count += 1;
            self.outside_first.get_or_insert(bar.end);
            self.outside_last = Some(bar.end);
        }
        self.previous=mark.equity; self.prior_index=index; self.exposed=mark.exposed;
        Ok(())
    }

    pub(super) fn finalize(self, count: usize) -> Result<DayEquity> {
        if self.exposed || self.trade_count != count {
            return Err(invalid("incomplete frozen session trade or position evidence"));
        }
        let mut rows = Vec::new();
        let mut returns = Vec::new();
        let mut prior = self.plan.initial_cash;
        let mut prior_cash = prior;
        let mut prior_unrealized=0.0;
        let mut coverage_rows = Vec::new();
        let (mut expected_total,mut observed_total)=(0,0);
        for (session,result) in self.plan.rows.iter().zip(self.results) {
            let (observed_at,equity,observed_cash,flat) = result.close.ok_or_else(||invalid(format!("missing actual frozen session closing observation: {}",session.date)))?;
            let expected = session.expected_starts(self.plan.width).count();
            if result.count>expected || !self.plan.coverage && self.plan.observed_timezone.is_none() && result.count!=expected {
                return Err(invalid(format!("incomplete frozen session replay bars: {}",session.date)));
            }
            if self.plan.coverage {
                let mut row=coverage(expected,result.count);
                row["sessionId"]=json!(session.date.to_string());
                row["missingBarRanges"]=json!(session.missing_ranges(self.plan.width,&result.starts));
                coverage_rows.push(row);
                expected_total+=expected;
                observed_total+=result.count;
            }
            let cash = result.realized_cash.unwrap_or(prior_cash);
            let pnl=equity-prior;
            let realized=cash-prior_cash;
            if prior>0.0 { returns.push(pnl/prior); }
            let mut row=json!({"sessionId":session.date.to_string(),"date":session.date.to_string(),
                "sessionOpen":text(session.open),"sessionClose":text(session.close),"observationTime":text(observed_at),
                "equity":equity,"flat":flat,"source":if self.plan.observed_timezone.is_some() { "replay_observed_bar_day" }
                    else { "replay_session_close" },"observedBarCount":result.count,"pnl":pnl});
            if self.plan.overnight {
                let unrealized=equity-observed_cash;
                let change=unrealized-prior_unrealized;
                if !same(observed_cash,cash) || !same(pnl,realized+change) {
                    return Err(invalid("session MTM change does not reconcile to realized and unrealized PnL"));
                }
                row["cash"]=json!(observed_cash);
                row["realizedPnl"]=json!(realized);
                row["unrealizedPnl"]=json!(unrealized);
                row["unrealizedPnlChange"]=json!(change);
                prior_unrealized=unrealized;
            } else if !flat || !same(cash,equity) || !same(pnl,realized) {
                return Err(invalid("session closing equity does not reconcile with its realized trade PnL"));
            }
            rows.push(row);
            prior=equity;
            prior_cash=cash;
        }
        if !same(prior,self.previous) {
            return Err(invalid("session equity does not reconcile with final economic PnL"));
        }
        let version=if self.plan.observed_timezone.is_some() {OBSERVED_VERSION} else if self.plan.overnight {OVERNIGHT_VERSION}
            else if self.plan.coverage {COVERAGE_VERSION} else {VERSION};
        let mut contract = json!({"schemaVersion":version,"status":"VERIFIED","sessionCount":rows.len(),"manifestHash":self.plan.digest,
            "window":self.plan.window,"initialCash":self.plan.initial_cash,
            "endingEquity":prior,"outsideSessionObservationCount":self.outside_count,
            "outsideSessionFirstObservationTime":self.outside_first.map(text),"outsideSessionLastObservationTime":self.outside_last.map(text)});
        let has_pauses=self.plan.rows.iter().any(|session|session.intervals.len()>1);
        if has_pauses {
            contract["sessionGridSchemaVersion"] = json!(MATCHING_GRID);
        }
        if let Some(timezone) = &self.plan.observed_timezone {
            contract["observationBasis"] = json!(OBSERVED_BASIS);
            contract["timezone"] = json!(timezone);
        }
        if self.plan.overnight {
            contract["overnightAllowed"]=json!(true);
            contract["accountingBasis"]=json!("SESSION_CLOSE_MTM_FEES_ON_REALIZATION");
            contract["terminalFlat"]=json!(true);
            contract["tradeRealizations"]=json!(self.trade_realizations);
        }
        if self.plan.coverage {
            let mut proof=coverage(expected_total,observed_total);
            if proof["coverageComplete"]!=true {
                return Err(invalid("requested-window missing bars exceed 0.5% or contain invalid timestamps"));
            }
            proof["basis"]=json!("OBSERVED_PRIMARY_REPLAY_BARS");
            proof["window"]=contract["window"].clone();
            proof["manifestHash"]=json!(self.plan.digest);
            proof["timeframe"]=json!(self.plan.timeframe);
            proof["sessions"]=json!(coverage_rows);
            if has_pauses { proof["sessionGridSchemaVersion"]=json!(MATCHING_GRID); }
            contract["coveragePolicy"]=coverage_policy();
            contract["replayBarCoverage"]=proof;
        }
        Ok(DayEquity {rows,contract,ending:prior,returns})
    }
}

#[cfg(test)]
mod window_tests {
    use super::*;

    #[test]
    fn sealed_window_only_projects_inward_and_keeps_exact_evidence() {
        let mut request = json!({
            "timeframe":"5m",
            "startTime":"2025-06-02T00:00:00.000001Z",
            "endTime":"2025-06-03T18:59:59.999999-05:00",
            "execution":{"researchSessionWindows":[
                {"date":"2025-06-02","startTime":"2025-06-02T00:00:00Z","sessionOpen":"2025-06-02T00:00:00Z",
                 "sessionClose":"2025-06-02T21:00:00Z","endTime":"2025-06-02T21:00:00Z"},
                {"date":"2025-06-03","startTime":"2025-06-02T22:00:00Z","sessionOpen":"2025-06-02T22:00:00Z",
                 "sessionClose":"2025-06-03T21:00:00Z","endTime":"2025-06-03T21:00:00Z"},
                {"date":"2025-06-04","startTime":"2025-06-03T22:00:00Z","sessionOpen":"2025-06-03T22:00:00Z",
                 "sessionClose":"2025-06-04T00:00:00Z","endTime":"2025-06-04T00:00:00Z"}
            ]}
        });
        let plan = Plan::compile(&request, None, 300, 10000.0).unwrap().unwrap();
        assert_eq!(plan.rows.len(), 1);
        assert_eq!(plan.rows[0].date.to_string(), "2025-06-03");
        assert_eq!(plan.window["startTime"], request["startTime"]);
        assert_eq!(plan.window["endTime"], "2025-06-03T23:59:59.999999Z");
        assert_eq!(plan.end, clock(&json!("2025-06-04T00:00:00Z")).unwrap() - 1);
        assert!(clock(&request["endTime"]).is_err());
        request["execution"]["researchSessionWindows"][1]["sessionOpen"] = json!("2025-06-02T22:00:00.000001Z");
        assert!(Plan::compile(&request, None, 300, 10000.0).is_err());
    }
}
