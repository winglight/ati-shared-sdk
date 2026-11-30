use serde_json::{Value, json};

use crate::{Result, invalid};

use super::{Bar, source_score::clock, timeframe_width};
use super::super::account::utc_clock;

struct Session {
    date: String,
    open: i64,
    close: i64,
    intervals: Vec<(i64,i64)>,
    grid: Vec<(i64, i64, i64)>,
    expected: i64,
    seen: i64,
    index: i64,
    missing: bool,
    mark: Option<Value>,
}

pub(super) struct Calendar {
    hash: String,
    score_hash: String,
    timezone: Value,
    coverage_identity: Value,
    lower: i64,
    upper: i64,
    score_start: i64,
    score_end: i64,
    step: i64,
    rows: Vec<Session>,
    cursor: usize,
    last: Option<(i64,i64,f64)>,
}

impl Calendar {
    pub(super) fn compile(packet: &Value, hash: &str, score_hash: &str, score_window: (i64,i64), origin: i64, timeframe: &str) -> Result<Self> {
        let step = timeframe_width(timeframe).filter(|width|*width<86_400).ok_or_else(||invalid("source_calendar_intraday_timeframe_required"))?;
        let (score_start,score_end) = score_window;
        let (lower,upper) = (clock(&packet["window"]["startTime"])?,clock(&packet["window"]["endTime"])?);
        let clip_start=lower.max(origin);
        let clip_end=upper.min(score_end);
        let sessions = packet["sessions"].as_array().filter(|rows| !rows.is_empty() && rows.len()<=10_000)
            .ok_or_else(||invalid("source_calendar_sessions_changed"))?;
        let mut rows = Vec::with_capacity(sessions.len());
        for row in sessions {
            let date=row["date"].as_str().ok_or_else(||invalid("missing source calendar date"))?.to_owned();
            let (open,close)=(clock(&row["sessionOpen"])?,clock(&row["sessionClose"])?);
            let mut intervals=Vec::<(i64,i64)>::new();
            if let Some(parts) = row["matchingIntervals"].as_array() {
                for part in parts {
                    let (first,last)=(clock(&part["startTime"])?,clock(&part["endTime"])?);
                    if first<open || last>close || first>=last || intervals.last().is_some_and(|(_,prior)|*prior>first) {
                        return Err(invalid("invalid source calendar matching interval"));
                    }
                    if let Some((_, end))=intervals.last_mut().filter(|(_,end)|*end==first) {*end=last;}
                    else {intervals.push((first,last));}
                }
            } else { intervals.push((open,close)); }
            if intervals.first().map(|(first,_)|*first)!=Some(open) || intervals.last().map(|(_,last)|*last)!=Some(close)
                || intervals.len()>1 && intervals.iter().any(|(first,last)|(first-open)%step!=0 || (last-open)%step!=0) {
                return Err(invalid("invalid source calendar interval envelope"));
            }
            let ceiling = |value: i64| -(-value).div_euclid(step);
            let mut expected=0;
            let mut grid=Vec::new();
            for &(first,last) in &intervals {
                let left=ceiling(clip_start-first).max(0);
                let right=ceiling(last.min(clip_end)-first);
                let size=(right-left).max(0);
                if size>0 {
                    grid.push((first+left*step,size,expected));
                    expected+=size;
                }
            }
            rows.push(Session {date,open,close,intervals,grid,expected,seen:0,index:-1,missing:false,mark:None});
        }
        let proof=&packet["coverage"][0];
        let coverage_identity=json!({"calendarVersion":proof["calendarVersion"],"calendarEvidenceHash":proof["calendarEvidenceHash"],
            "calendarEvidenceBounds":proof["calendarEvidenceBounds"]});
        Ok(Self{hash:hash.to_owned(),score_hash:score_hash.to_owned(),timezone:packet["timezone"].clone(),coverage_identity,
            lower,upper,score_start,score_end,step,rows,cursor:0,last:None})
    }

    pub(super) fn assert_gap(&self, start: i64, end: i64) -> Result<()> {
        if start<self.lower || end<start || end>self.upper.min(self.score_end) { return Err(invalid("source_calendar_gap_outside_coverage")); }
        if self.rows.iter().flat_map(|row|&row.intervals).any(|(first,last)|*first<end && *last>start) {
            return Err(invalid("source_calendar_gap_contains_trading"));
        }
        Ok(())
    }

    pub(super) fn observe(&mut self, bar: Bar, equity: f64) -> Result<()> {
        if bar.end-bar.start!=self.step {return Err(invalid("source_calendar_bar_clock"));}
        while self.rows.get(self.cursor).is_some_and(|row|bar.start>=row.close) { self.cursor+=1; }
        let row=self.rows.get_mut(self.cursor).ok_or_else(||invalid("source_calendar_bar_outside_schedule"))?;
        let slot=row.grid.iter().find_map(|&(first,count,offset)| {
            let elapsed=bar.start-first;
            (elapsed>=0 && elapsed%self.step==0 && elapsed/self.step<count).then_some(offset+elapsed/self.step)
        }).ok_or_else(||invalid("source_calendar_unexpected_trading_bar"))?;
        if slot<=row.index {return Err(invalid("source_calendar_repeated_bar"));}
        if bar.end>row.close {return Err(invalid("source_calendar_bar_crosses_close"));}
        row.missing|=slot!=row.index+1;
        row.index=slot;
        row.seen+=1;
        if bar.end==row.close {row.mark=Some(json!({"sessionId":row.date,"date":row.date,"closeTime":utc_clock(bar.end),"equity":equity}));}
        self.last=Some((bar.start,bar.end,equity));
        Ok(())
    }

    pub(super) fn finish(self) -> Result<Value> {
        let (opened,closed,equity)=self.last.ok_or_else(||invalid("source_calendar_no_observations"))?;
        if self.rows.iter().any(|row| row.missing || row.seen!=row.expected || row.index!=row.expected-1) {
            return Err(invalid("source_calendar_prefix_or_score_history_missing"));
        }
        if closed<self.score_end { self.assert_gap(closed,self.score_end)?; }
        let (mut observations,mut returns,mut partial,mut missing)=(Vec::new(),Vec::new(),Vec::new(),Vec::new());
        let mut prior:Option<(i64,&Value,bool)>=None;
        let mut nonpositive=None;
        for row in &self.rows {
            if row.close<self.score_start || row.open>=self.score_end {continue;}
            let Some(mark)=&row.mark else {
                if row.close<=self.score_end {missing.push(&row.date);}
                partial.push(json!({"sessionId":row.date,"reason":if row.close>self.score_end {"PARTIAL_END"}else{"ACTUAL_CLOSE_MISSING"}}));
                prior=None;
                continue;
            };
            let complete=row.seen==row.expected;
            let mut item=mark.clone();
            item["observedBarCount"]=json!(row.seen);
            item["expectedBarCount"]=json!(row.expected);
            item["complete"]=json!(complete);
            item["fullSessionInsideScore"]=json!(row.open>=self.score_start && row.close<=self.score_end);
            observations.push(item);
            let value=mark["equity"].as_f64().expect("source session equity");
            if nonpositive.is_none() && value<=0.0 {
                nonpositive=Some(json!({"sessionId":row.date,"date":row.date,"closeTime":mark["closeTime"],"equity":value,
                    "previousCloseTime":prior.map(|(_,m,_)|&m["closeTime"]),"startEquity":prior.map(|(_,m,_)|&m["equity"])}));
            }
            if let Some((_, previous, _))=prior.filter(|(close,_,full)|complete && *full && *close>=self.score_start) {
                if nonpositive.is_none() {
                    let start=previous["equity"].as_f64().expect("source session starting equity");
                    returns.push(json!({"sessionId":row.date,"date":row.date,"previousCloseTime":previous["closeTime"],
                        "closeTime":mark["closeTime"],"startEquity":start,"equity":value,"pnl":value-start,"return":value/start-1.0,"complete":true}));
                }
            } else { partial.push(json!({"sessionId":row.date,"reason":if complete {"NO_COMPLETE_IN_WINDOW_PREVIOUS_CLOSE"}else{"INCOMPLETE_ACTUAL_SESSION"}})); }
            if !complete && row.close<=self.score_end {missing.push(&row.date);}
            prior=Some((row.close,mark,complete));
        }
        let mut evidence=json!({"schemaVersion":"source-session-evidence.v1","sourceContractHash":self.score_hash,"calendarHash":self.hash,
            "timezone":self.timezone,"session":"ETH","scoreStart":utc_clock(self.score_start),"scoreEndExclusive":utc_clock(self.score_end),
            "status":if missing.is_empty(){"COMPLETE"}else{"INCOMPLETE"},"missingSessions":missing,"sessionObservations":observations,
            "sessionReturnObservations":if nonpositive.is_some(){vec![]}else{returns},"partialObservations":partial,
            "lastObservedAt":utc_clock(closed),"lastEquity":equity,"completeCalendarIdentity":self.coverage_identity,"observationOnly":true,
            "checkpoint":{"schemaVersion":"source-score-calendar-state.v1","sourceContractHash":self.score_hash,"calendarHash":self.hash,
                "seen":self.rows.iter().map(|row|row.seen).collect::<Vec<_>>(),"indices":self.rows.iter().map(|row|row.index).collect::<Vec<_>>(),
                "missing":self.rows.iter().map(|row|row.missing).collect::<Vec<_>>(),"closes":self.rows.iter().map(|row|&row.mark).collect::<Vec<_>>(),
                "cursor":self.cursor,"lastOpen":utc_clock(opened),"lastClose":utc_clock(closed),"lastEquity":equity}});
        if let Some(nonpositive)=nonpositive {evidence["nonpositiveEquity"]=nonpositive;}
        Ok(evidence)
    }

    pub(super) fn validate_terminal(&self) -> Result<()> {
        for (index, row) in self.rows.iter().enumerate().take(self.cursor + 1) {
            let required = if index < self.cursor { row.expected } else { row.index + 1 };
            if row.missing || row.seen != required || row.index != required - 1 {
                return Err(invalid("source_calendar_prefix_or_score_history_missing"));
            }
        }
        Ok(())
    }
}
