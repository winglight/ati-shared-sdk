use std::{collections::{BTreeMap, BTreeSet}, sync::Arc};

use chrono::DateTime;
use chrono_tz::America::New_York;
use serde_json::Value;

use crate::{Result, invalid};

use super::{Bar, ScalarValue, decimal::parts as decimal_parts};

const MAX_POC_BAR_BINS: i128 = 4096;
const MAX_POC_SESSION_MINUTES: i64 = 390;

#[derive(Clone)]
pub(super) struct Calendar(Arc<[(i64,i64)]>);

impl Calendar {
    pub(super) fn compile(rows: Vec<(i64,i64)>) -> Result<Self> {
        if rows.is_empty() || rows.iter().any(|&(open,close)|open>=close || open%60!=0 || close%60!=0)
            || rows.windows(2).any(|pair|pair[0].1>pair[1].0) {
            return Err(invalid("invalid frozen US cash feature calendar"));
        }
        Ok(Self(rows.into()))
    }

    fn session(&self, minute: i64) -> Option<(usize,i64,i64)> {
        let index=self.0.partition_point(|(open,_)|*open<=minute).checked_sub(1)?;
        let (open,close)=self.0[index];
        (minute<close).then_some((index,open,close))
    }
}

pub(super) struct Kernel {
    calendar: Option<Calendar>,
    state: State,
}

enum State {
    Ohlc {
        coverage: f64,
        opening_tolerance: i64,
        session: Option<usize>,
        first: i64,
        count: usize,
        open: f64,
        high: f64,
        low: f64,
    },
    Poc {
        tick: TickGrid,
        session: Option<usize>,
        sealed: Option<(usize,Option<f64>)>,
        count: usize,
        ranges: Vec<(i64, i64, f64)>,
        volume: f64,
        price_volume: f64,
    },
}

impl Kernel {
    pub(super) fn compile(kind: &str, width: i64, parameters: &Value) -> Result<Self> {
        if width!=60 {
            return Err(invalid("US cash-session features require 1m source bars"));
        }
        let object=parameters.as_object().ok_or_else(||invalid("invalid US cash feature parameters"))?;
        let state=if kind=="us_cash_session_ohlc" {
            if object.keys().any(|key|!matches!(key.as_str(),"minimumCoverage"|"openingToleranceMinutes")) {
                return Err(invalid("unknown US cash OHLC parameter"));
            }
            let coverage=parameters.get("minimumCoverage").map_or(Some(0.9),Value::as_f64)
                .filter(|value|*value>0.0 && *value<=1.0).ok_or_else(||invalid("invalid US cash OHLC coverage"))?;
            let opening_tolerance=parameters.get("openingToleranceMinutes").map_or(Some(5),Value::as_i64)
                .filter(|value|(1..=390).contains(value)).ok_or_else(||invalid("invalid US cash opening tolerance"))?*60;
            State::Ohlc {coverage,opening_tolerance,session:None,first:0,count:0,open:0.0,high:0.0,low:0.0}
        } else {
            if object.keys().any(|key|key!="tickSize") {
                return Err(invalid("unknown US cash POC parameter"));
            }
            let tick=parameters.get("tickSize").map_or(Some(0.25),Value::as_f64)
                .filter(|value|value.is_finite() && *value>0.0).ok_or_else(||invalid("invalid US cash POC tick size"))?;
            State::Poc {tick:TickGrid::new(tick)?,session:None,sealed:None,count:0,ranges:Vec::new(),volume:0.0,price_volume:0.0}
        };
        Ok(Self {calendar:None,state})
    }

    pub(super) fn bind(&mut self, calendar: Option<&Calendar>) -> Result<()> {
        let calendar = calendar.ok_or_else(||invalid("missing frozen US cash feature calendar"))?;
        self.calendar=Some(calendar.clone());
        Ok(())
    }

    pub(super) fn append(&mut self, bar: Bar, values: &mut Vec<ScalarValue>) -> Result<()> {
        if bar.start % 60 != 0 || bar.end != bar.start+60 {
            return Err(invalid("US cash-session features require minute-aligned source bars"));
        }
        let calendar=self.calendar.as_ref().ok_or_else(||invalid("missing frozen US cash feature calendar"))?;
        let session=calendar.session(bar.start);
        match &mut self.state {
            State::Ohlc {coverage,opening_tolerance,session:active,first,count,open,high,low} => {
                let mut output=[None;5];
                if let Some((index,opened,closed))=session {
                    validate_ohlc(bar)?;
                    if *active!=Some(index) {
                        *active=Some(index);
                        *first=bar.start;
                        *count=0;
                        *open=bar.open;
                        *high=bar.high;
                        *low=bar.low;
                    }
                    *count+=1;
                    *high=high.max(bar.high);
                    *low=low.min(bar.low);
                    let required=(((closed-opened)/60) as f64 * *coverage).ceil() as usize;
                    if bar.end==closed && *count>=required && *first<opened+*opening_tolerance {
                        output=[Some(*open),Some(*high),Some(*low),Some(bar.close),
                            (*high>*low).then(||(bar.close-*low)/(*high-*low))];
                    }
                }
                values.extend(output.map(scalar));
            },
            State::Poc {tick,session:active,sealed,count,ranges,volume,price_volume} => {
                let Some((index,opened,closed))=session else {
                    values.push(ScalarValue::Null);
                    return Ok(());
                };
                if *active!=Some(index) {
                    *active=Some(index);
                    *count=0;
                    ranges.clear();
                    *volume=0.0;
                    *price_volume=0.0;
                }
                let output=sealed.filter(|(session,_)|*session+1==index).and_then(|(_,value)|value);
                values.push(scalar(output));
                validate_ohlc(bar)?;
                if !bar.volume.is_finite() || bar.volume<0.0 {
                    return Err(invalid("US cash-session POC requires finite nonnegative volume"));
                }
                let bins=[bar.open,bar.high,bar.low,bar.close].map(|price|tick.index(price));
                let [Some(_),Some(high),Some(low),Some(_)]=bins else {
                    return Err(invalid("US cash-session OHLC is off its configured tick grid"));
                };
                let size = i128::from(high) - i128::from(low) + 1;
                if size > MAX_POC_BAR_BINS {
                    return Err(invalid(format!("US cash-session POC bar {} spans {size} price bins (limit {MAX_POC_BAR_BINS})", session_minute(bar.start))));
                }
                if *count >= MAX_POC_SESSION_MINUTES as usize {
                    return Err(invalid(format!("US cash-session POC session {} received {} minutes (limit {MAX_POC_SESSION_MINUTES})", session_minute(opened), *count + 1)));
                }
                let per_bin=bar.volume / size as f64;
                if per_bin!=0.0 {
                    ranges.push((low, high, per_bin));
                }
                *count+=1;
                *volume+=bar.volume;
                *price_volume+=(bar.high+bar.low+bar.close)*bar.volume;
                if bar.end==closed {
                    let value=(*count as i64==(closed-opened)/60 && !ranges.is_empty())
                        .then(||poc(ranges,*tick,*price_volume/(3.0 * *volume)));
                    ranges.clear();
                    *sealed=Some((index,value));
                }
            }
        }
        Ok(())
    }
}

fn session_minute(timestamp: i64) -> String {
    DateTime::from_timestamp(timestamp, 0)
        .map(|time| time.with_timezone(&New_York).format("%Y-%m-%d %H:%M %Z").to_string())
        .unwrap_or_else(|| format!("unix:{timestamp}"))
}

fn scalar(value: Option<f64>) -> ScalarValue {
    value.map_or(ScalarValue::Null, ScalarValue::Number)
}

fn validate_ohlc(bar: Bar) -> Result<()> {
    if ![bar.open,bar.high,bar.low,bar.close].iter().all(|number|number.is_finite())
        || bar.low>bar.open.min(bar.close) || bar.open.max(bar.close)>bar.high {
        return Err(invalid("US cash-session minute OHLC is inconsistent"));
    }
    Ok(())
}

#[derive(Clone, Copy)]
struct TickGrid {
    size: f64,
    decimal: Option<(i128,i128)>,
}

impl TickGrid {
    fn new(size: f64) -> Result<Self> {
        // Binary powers such as a quarter point never need decimal arithmetic.
        let decimal = if size.to_bits() & ((1u64<<52)-1) == 0 { None } else {
            Some(decimal_parts(size).ok_or_else(||invalid("US cash POC tick size is outside the decimal grid range"))?)
        };
        Ok(Self {size,decimal})
    }

    fn index(self, price: f64) -> Option<i64> {
        if let Some((numerator,denominator))=self.decimal {
            let (value,scale)=decimal_parts(price)?;
            let dividend=value.checked_mul(denominator)?;
            let divisor=scale.checked_mul(numerator)?;
            if dividend % divisor != 0 { return None; }
            return (dividend/divisor).try_into().ok();
        }
        let scaled=price/self.size;
        (scaled.fract()==0.0 && scaled>=i64::MIN as f64 && scaled<i64::MAX as f64).then_some(scaled as i64)
    }

    fn price(self, index: i64) -> f64 {
        if let Some((numerator,denominator))=self.decimal
            && let Some(coefficient)=i128::from(index).checked_mul(numerator) {
            return coefficient as f64 / denominator as f64;
        }
        index as f64 * self.size
    }
}

fn poc(ranges: &[(i64, i64, f64)], tick: TickGrid, vwap: f64) -> f64 {
    // Only the boundaries can change a tick's weight. Sum active minutes in
    // chronological order to match the former per-tick accumulation.
    let mut events = BTreeMap::<i128, Vec<(usize, bool)>>::new();
    for (index, &(low, high, _)) in ranges.iter().enumerate() {
        events.entry(i128::from(low)).or_default().push((index, true));
        events.entry(i128::from(high) + 1).or_default().push((index, false));
    }
    let mut events = events.into_iter().peekable();
    let mut active = BTreeSet::new();
    let mut spans = Vec::new();
    while let Some((low, changes)) = events.next() {
        for (index, enters) in changes {
            if enters {
                active.insert(index);
            } else {
                active.remove(&index);
            }
        }
        if let Some(&(end, _)) = events.peek().filter(|_| !active.is_empty()) {
            let weight = active.iter().fold(0.0, |sum, &index| sum + ranges[index].2);
            spans.push((low as i64, (end - 1) as i64, weight));
        }
    }

    let maximum = spans.iter().map(|span| span.2).fold(0.0, f64::max);
    let nearest: Vec<_> = spans.into_iter().filter(|span| maximum - span.2 <= 1e-9)
        .map(|(low, high, _)| {
            let right = first_tick(low, high, |index| tick.price(index) >= vwap);
            let right_distance = (tick.price(right) - vwap).abs();
            let left_distance = (tick.price(right.saturating_sub(1).max(low)) - vwap).abs();
            (low, right, right_distance.min(left_distance))
        }).collect();
    let min_distance = nearest.iter().map(|span| span.2).fold(f64::INFINITY, f64::min);
    nearest.into_iter().find(|span| span.2 - min_distance <= 1e-12)
        .map_or(f64::INFINITY, |(low, right, _)| {
            tick.price(first_tick(low, right, |index| (tick.price(index) - vwap).abs() - min_distance <= 1e-12))
        })
}

fn first_tick(mut low: i64, mut high: i64, predicate: impl Fn(i64) -> bool) -> i64 {
    while low < high {
        let middle = (i128::from(low) + (i128::from(high) - i128::from(low)) / 2) as i64;
        if predicate(middle) {
            high = middle;
        } else {
            low = middle + 1;
        }
    }
    low
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn price_bins_use_the_decimal_tick_grid() {
        let grid=TickGrid::new(0.05).unwrap();
        assert_eq!(grid.index(199.05),Some(3981));
        assert_eq!(grid.index(199.05000000000004),None);
        assert_eq!(grid.price(3981),199.05);
    }

    #[test]
    fn prior_session_poc_seals_exact_ticks_above_4096_bins() {
        for (stride, last_width, expected) in [(11, 4, 20511.50), (11, 5, 20511.50), (16, 4, 20744.00)] {
            let open = 1_732_717_800;
            let next_open = open + 2 * 24 * 60 * 60;
            let calendar = Calendar::compile(vec![(open, open + 390 * 60), (next_open, next_open + 210 * 60)]).unwrap();
            let mut kernel = Kernel::compile("us_cash_prior_session_poc", 60, &serde_json::json!({})).unwrap();
            kernel.bind(Some(&calendar)).unwrap();
            let mut output = Vec::new();
            for minute in 0..390 {
                let width = match minute {
                    0..=371 => 11,
                    372 => last_width,
                    _ => 0,
                };
                let low = if width > 0 { (80_000 + stride * minute) as f64 * 0.25 } else { 20_000.0 };
                let high = low + (width - 1).max(0) as f64 * 0.25;
                let start = open + minute * 60;
                kernel.append(Bar {start, end: start + 60, open: low, high, low, close: low,
                    ny_close_second: 0, volume: width as f64, source_flags: 0}, &mut output).unwrap();
            }
            assert!(output.iter().all(|value| matches!(value, ScalarValue::Null)));
            kernel.append(Bar {start: next_open, end: next_open + 60, open: 20_000.0, high: 20_000.0,
                low: 20_000.0, close: 20_000.0, ny_close_second: 0, volume: 0.0, source_flags: 0}, &mut output).unwrap();
            assert!(matches!(output[390], ScalarValue::Number(value) if value == expected));
        }
    }

    #[test]
    fn prior_session_poc_resolves_overlap_and_vwap_ties() {
        let tick = TickGrid::new(0.25).unwrap();
        assert_eq!(poc(&[(400, 410, 1.0), (406, 412, 0.5)], tick, 101.625), 101.5);
        assert_eq!(poc(&[(400, 400, 1.0), (404, 404, 1.0)], tick, 100.5), 100.0);
    }
}
