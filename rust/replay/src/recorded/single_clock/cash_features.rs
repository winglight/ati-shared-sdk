use std::{collections::BTreeMap, sync::Arc};

use serde_json::Value;

use crate::{Result, invalid};

use super::{Bar, ScalarValue, decimal::parts as decimal_parts};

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

    pub(super) fn retain_prior_poc_bars(
        &self, bars: impl Iterator<Item = Result<Bar>>, limit: usize,
    ) -> Result<Arc<[Bar]>> {
        let mut retained = Vec::new();
        let mut previous_outside = false;
        for bar in bars {
            let bar = bar?;
            let outside = self.session(bar.start).is_none();
            // The first observed outside-session close publishes null. Later
            // outside rows leave both that value and the session state intact.
            if !outside || !previous_outside {
                if retained.len() == limit {
                    return Err(invalid("RUST_STUDIO_SOURCE_LIMIT"));
                }
                retained.push(bar);
            }
            previous_outside = outside;
        }
        Ok(retained.into())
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
        profile: BTreeMap<i64,f64>,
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
            State::Poc {tick:TickGrid::new(tick)?,session:None,sealed:None,count:0,profile:BTreeMap::new(),volume:0.0,price_volume:0.0}
        };
        Ok(Self {calendar:None,state})
    }

    pub(super) fn bind(&mut self, calendar: Option<&Calendar>) -> Result<()> {
        let calendar = calendar.ok_or_else(||invalid("missing frozen US cash feature calendar"))?;
        self.calendar=Some(calendar.clone());
        Ok(())
    }

    pub(super) fn is_prior_poc(&self) -> bool {
        matches!(self.state, State::Poc { .. })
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
            State::Poc {tick,session:active,sealed,count,profile,volume,price_volume} => {
                let Some((index,opened,closed))=session else {
                    values.push(ScalarValue::Null);
                    return Ok(());
                };
                if *active!=Some(index) {
                    *active=Some(index);
                    *count=0;
                    profile.clear();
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
                let size=high.checked_sub(low).and_then(|distance|distance.checked_add(1))
                    .filter(|size|*size<=4096).ok_or_else(||invalid("US cash-session bar exceeds 4096 price bins"))?;
                let per_bin=bar.volume / size as f64;
                if per_bin!=0.0 {
                    for bin in low..=high { *profile.entry(bin).or_default()+=per_bin; }
                }
                if profile.len()>4096 { return Err(invalid("US cash-session profile exceeds 4096 active bins")); }
                *count+=1;
                *volume+=bar.volume;
                *price_volume+=(bar.high+bar.low+bar.close)*bar.volume;
                if bar.end==closed {
                    let value=(*count as i64==(closed-opened)/60 && !profile.is_empty())
                        .then(||poc(profile,*tick,*price_volume/(3.0 * *volume)));
                    *sealed=Some((index,value));
                }
            }
        }
        Ok(())
    }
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

fn poc(profile: &BTreeMap<i64,f64>, tick: TickGrid, vwap: f64) -> f64 {
    let max_volume=profile.values().copied().fold(0.0,f64::max);
    let prices=|| profile.iter().filter(|(_,volume)|max_volume-**volume<=1e-9)
        .map(|(bin,_)|tick.price(*bin));
    let min_distance=prices().map(|price|(price-vwap).abs()).fold(f64::INFINITY,f64::min);
    prices().filter(|price|(*price-vwap).abs()-min_distance<=1e-12).fold(f64::INFINITY,f64::min)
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
}
