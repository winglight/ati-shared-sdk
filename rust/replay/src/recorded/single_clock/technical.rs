use std::collections::VecDeque;

use chrono::{DateTime, NaiveDate, NaiveTime};
use chrono_tz::Tz;
use serde_json::Value;

use crate::{Result, invalid};

use super::Bar;

enum SessionVwapPrice {
    Close,
    Hlc3,
}

pub(super) struct SessionVwap {
    price: SessionVwapPrice,
    timezone: Tz,
    reset: NaiveTime,
    session: Option<NaiveDate>,
    price_volume: f64,
    volume: f64,
}

impl SessionVwap {
    pub(super) fn new(source: &str, timezone: &str, reset: &str) -> Result<Self> {
        let price = match source {
            "close" => SessionVwapPrice::Close,
            "hlc3" => SessionVwapPrice::Hlc3,
            _ => return Err(invalid("historical session VWAP requires close or HLC3")),
        };
        let timezone = timezone.parse::<Tz>()
            .map_err(|_| invalid("historical session VWAP requires an IANA timezone"))?;
        let reset = reset.parse::<NaiveTime>().ok().filter(|time| {
            time.format("%H:%M:%S").to_string() == reset
        }).ok_or_else(|| invalid("historical session VWAP requires an HH:MM:SS reset time"))?;
        Ok(Self { price, timezone, reset, session: None, price_volume: 0.0, volume: 0.0 })
    }

    pub(super) fn update(&mut self, bar: Bar) -> Option<f64> {
        let local = DateTime::from_timestamp(bar.start, 0)?.with_timezone(&self.timezone);
        let date = local.date_naive();
        let session = if local.time() < self.reset { date.pred_opt()? } else { date };
        if self.session != Some(session) {
            self.session = Some(session);
            self.price_volume = 0.0;
            self.volume = 0.0;
        }
        let price = match self.price {
            SessionVwapPrice::Close => bar.close,
            SessionVwapPrice::Hlc3 => (bar.high + bar.low + bar.close) / 3.0,
        };
        if price.is_finite() && bar.volume.is_finite() && bar.volume > 0.0 {
            self.price_volume += price * bar.volume;
            self.volume += bar.volume;
        }
        (self.volume > 0.0).then(|| self.price_volume / self.volume)
    }
}

pub(super) struct FullWindow {
    length: usize,
    values: VecDeque<Option<f64>>,
    missing: usize,
}

impl FullWindow {
    pub(super) fn new(length: u32) -> Self {
        Self { length: length as usize, values: VecDeque::new(), missing: 0 }
    }

    pub(super) fn push(&mut self, value: Option<f64>) {
        if self.values.len() == self.length {
            self.missing -= usize::from(self.values.pop_front().expect("full window").is_none());
        }
        self.missing += usize::from(value.is_none());
        self.values.push_back(value);
    }

    pub(super) fn mean(&self) -> Option<f64> {
        (self.values.len() == self.length && self.missing == 0).then(||
            self.values.iter().copied().flatten().sum::<f64>() / self.length as f64)
    }

    pub(super) fn stddev(&self, mean: f64) -> f64 {
        (self.values.iter().copied().flatten().map(|value| (value - mean).powf(2.0)).sum::<f64>()
            / self.length as f64).sqrt()
    }
}

#[derive(Clone)]
struct DirectionalRange {
    length: u32,
    previous: Option<Bar>,
    count: u32,
    totals: [f64; 3],
}

impl DirectionalRange {
    fn new(length: u32) -> Self {
        Self { length, previous: None, count: 0, totals: [0.0; 3] }
    }

    fn update(&mut self, bar: Bar) -> Option<(f64, f64)> {
        let prior = self.previous.replace(bar)?;
        let up = bar.high - prior.high;
        let down = prior.low - bar.low;
        let plus = if up > down && up > 0.0 { up } else { 0.0 };
        let minus = if down > up && down > 0.0 { down } else { 0.0 };
        let range = (bar.high - bar.low).max((bar.high - prior.close).abs()).max((bar.low - prior.close).abs());
        let seed = self.count < self.length;
        for (total, current) in self.totals.iter_mut().zip([range, plus, minus]) {
            *total = if seed { *total + current } else { *total - *total / f64::from(self.length) + current };
        }
        self.count += 1;
        let [range, plus, minus] = self.totals;
        (self.count >= self.length && range > 0.0).then(|| (100.0 * (plus/range), 100.0 * (minus/range)))
    }
}

pub(super) struct DirectionalMovement {
    range: DirectionalRange,
    smoothing: u32,
    initial: Option<f64>,
    running: Option<f64>,
    next_index: usize,
}

pub(super) struct DirectionalSeed {
    range: DirectionalRange,
    count: u32,
    sum: f64,
    target: u32,
}

impl DirectionalSeed {
    pub(super) fn observe(&mut self, bar: Bar) {
        if self.ready() { return; }
        if let Some(dx) = self.range.update(bar).and_then(directional_strength) {
            self.count += 1;
            self.sum += dx;
        }
    }

    pub(super) fn ready(&self) -> bool { self.count == self.target }

    fn mean(&self) -> Option<f64> { self.ready().then(|| self.sum / f64::from(self.target)) }
}

impl DirectionalMovement {
    pub(super) fn new(length: u32, smoothing: u32) -> Self {
        Self { range: DirectionalRange::new(length), smoothing, initial: None, running: None, next_index: 0 }
    }

    pub(super) fn initialize(&mut self, bars: &[Bar]) {
        // The saved DMI contract backfills the nominal seed index even when
        // some early DX values were undefined. Pre-read the seed to retain
        // that contract, then stream the actual indicator and position state.
        let mut seed = self.seed();
        for &bar in bars {
            seed.observe(bar);
            if seed.ready() { break; }
        }
        self.bind_seed(&seed);
    }

    pub(super) fn seed(&self) -> DirectionalSeed {
        DirectionalSeed { range:self.range.clone(), count:0, sum:0.0, target:self.smoothing }
    }

    pub(super) fn bind_seed(&mut self, seed: &DirectionalSeed) { self.initial = seed.mean(); }

    pub(super) fn update(&mut self, bar: Bar) -> [Option<f64>; 4] {
        let index = self.next_index;
        self.next_index += 1;
        let direction = self.range.update(bar);
        let first = self.range.length as usize + self.smoothing as usize - 1;
        let adx = if index == first {
            self.running = self.initial;
            self.running
        } else if index > first {
            self.running.zip(direction.and_then(directional_strength)).map(|(previous, dx)| {
                let value = (previous * f64::from(self.smoothing - 1) + dx) / f64::from(self.smoothing);
                self.running = Some(value);
                value
            })
        } else { None };
        [direction.map(|(plus,_)| plus),direction.map(|(_,minus)| minus),adx,None]
    }
}

fn directional_strength((plus, minus): (f64, f64)) -> Option<f64> {
    let total = plus + minus;
    (total > 0.0).then(|| 100.0 * ((plus - minus).abs() / total))
}

pub(super) struct WeightedMean {
    length: usize,
    divisor: f64,
    window: VecDeque<f64>,
    sum: f64,
    weighted_sum: f64,
}

impl WeightedMean {
    pub(super) fn new(length: u32) -> Self {
        let count = f64::from(length);
        Self { length: length as usize, divisor: count * (count + 1.0) / 2.0,
            window: VecDeque::new(), sum: 0.0, weighted_sum: 0.0 }
    }

    pub(super) fn update(&mut self, value: Option<f64>) -> Option<f64> {
        let Some(value) = value else {
            self.window.clear();
            self.sum = 0.0;
            self.weighted_sum = 0.0;
            return None;
        };
        if self.window.len() == self.length {
            self.weighted_sum -= self.sum;
            self.sum -= self.window.pop_front().expect("full weighted average");
        }
        self.weighted_sum += (self.window.len() + 1) as f64 * value;
        self.window.push_back(value);
        self.sum += value;
        (self.window.len() == self.length).then(|| self.weighted_sum / self.divisor)
    }
}

pub(super) struct HullMean {
    half: WeightedMean,
    full: WeightedMean,
    difference: WeightedMean,
}

impl HullMean {
    pub(super) fn new(length: u32) -> Self {
        Self { half: WeightedMean::new((length / 2).max(1)), full: WeightedMean::new(length),
            difference: WeightedMean::new(length.isqrt().max(1)) }
    }

    pub(super) fn update(&mut self, value: Option<f64>) -> Option<f64> {
        let half = self.half.update(value);
        let full = self.full.update(value);
        self.difference.update(half.zip(full).map(|(half, full)| 2.0 * half - full))
    }
}

pub(super) struct PineAtr {
    length: u32,
    count: u32,
    prior_close: Option<f64>,
    seed_sum: f64,
    value: Option<f64>,
}

impl PineAtr {
    pub(super) fn new(length: u32) -> Self {
        Self { length, count: 0, prior_close: None, seed_sum: 0.0, value: None }
    }

    pub(super) fn update(&mut self, bar: Bar) -> Option<f64> {
        let range = self.prior_close.replace(bar.close).map_or(bar.high - bar.low, |close| {
            (bar.high - bar.low).max((bar.high - close).abs()).max((bar.low - close).abs())
        });
        let length = f64::from(self.length);
        if let Some(value) = self.value {
            let alpha = 1.0 / length;
            self.value = Some(alpha * range + (1.0 - alpha) * value);
        } else {
            self.seed_sum += range;
            self.count += 1;
            if self.count == self.length {
                self.value = Some(self.seed_sum / length);
            }
        }
        self.value
    }
}

#[derive(Default)]
pub(super) struct Obv {
    previous: Option<f64>,
    volume: f64,
}

impl Obv {
    pub(super) fn update(&mut self, close: f64, volume: f64) -> Result<f64> {
        if !close.is_finite() || !volume.is_finite() || volume < 0.0 {
            return Err(invalid("obv requires finite prices and nonnegative volume"));
        }
        if let Some(previous) = self.previous.replace(close) {
            if close > previous { self.volume += volume; }
            if close < previous { self.volume -= volume; }
        }
        if !self.volume.is_finite() {
            return Err(invalid("obv cumulative volume is not finite"));
        }
        Ok(self.volume)
    }
}

pub(super) enum Statistic {
    Mean,
    StdDev,
    ZScore,
    Median,
    Quantile(f64),
    Rank,
}

pub(super) struct RollingStatistic {
    kind: Statistic,
    length: usize,
    minimum: usize,
    include: bool,
    window: VecDeque<Option<f64>>,
    sample: Vec<f64>,
    partials: Vec<f64>,
}

impl RollingStatistic {
    pub(super) fn compile(name: &str, params: &Value) -> Result<Option<Self>> {
        let kind = match name {
            "rolling_mean" => Statistic::Mean,
            "rolling_stddev" => Statistic::StdDev,
            "rolling_zscore" => Statistic::ZScore,
            "rolling_median" => Statistic::Median,
            "rolling_percentile_rank" => Statistic::Rank,
            "rolling_quantile" => {
                let quantile = params["quantile"].as_f64().or_else(|| params["quantile"].is_null().then_some(0.5))
                    .filter(|value| (0.0..=1.0).contains(value)).ok_or_else(|| invalid("invalid rolling quantile"))?;
                if !params["interpolation"].is_null() && params["interpolation"] != "linear" {
                    return Err(invalid("invalid rolling quantile interpolation"));
                }
                Statistic::Quantile(quantile)
            }
            _ => return Ok(None),
        };
        let fields = |limit: &str| invalid(format!("invalid rolling statistic {limit}"));
        let window = &params["window"];
        if !window.is_null() && window["type"] != "rolling_bars" {
            return Err(fields("window"));
        }
        let length = window["bars"].as_u64().or_else(|| window.is_null().then_some(20))
            .and_then(|value| usize::try_from(value).ok()).filter(|n| *n > 0).ok_or_else(|| fields("window length"))?;
        let minimum = params["minimumPeriods"].as_u64().or_else(|| params["minimumPeriods"].is_null().then_some(20))
            .and_then(|value| usize::try_from(value).ok()).filter(|n| (1..=length).contains(n))
            .ok_or_else(|| fields("minimumPeriods"))?;
        let include = params["includeCurrent"].as_bool().or_else(|| params["includeCurrent"].is_null().then_some(true))
            .ok_or_else(|| fields("includeCurrent"))?;
        Ok(Some(Self { kind, length, minimum, include, window: VecDeque::new(),
            sample: Vec::new(), partials: Vec::new() }))
    }

    fn push(&mut self, value: Option<f64>) {
        if self.window.len() == self.length {
            self.window.pop_front();
        }
        self.window.push_back(value);
    }

    pub(super) fn update(&mut self, current: Option<f64>) -> Option<f64> {
        let current = current.filter(|value| value.is_finite());
        if self.include { self.push(current); }
        self.sample.clear();
        self.sample.extend(self.window.iter().copied().flatten());
        if !self.include { self.push(current); }
        let count = self.sample.len();
        if count < self.minimum { return None; }
        let denominator = count as f64;
        match self.kind {
            Statistic::Mean | Statistic::StdDev | Statistic::ZScore => {
                let mean = precise_sum(self.sample.iter().copied(), &mut self.partials) / denominator;
                if matches!(self.kind, Statistic::Mean) { return Some(mean); }
                let deviation = (precise_sum(self.sample.iter().map(|value| (value - mean).powf(2.0)),
                    &mut self.partials) / denominator).sqrt();
                if matches!(self.kind, Statistic::ZScore) {
                    return current.filter(|_| deviation != 0.0).map(|value| (value - mean) / deviation);
                }
                Some(deviation)
            }
            Statistic::Median | Statistic::Quantile(_) => {
                self.sample.sort_unstable_by(f64::total_cmp);
                if matches!(self.kind, Statistic::Median) {
                    let center = count / 2;
                    return Some(if count.is_multiple_of(2) { (self.sample[center - 1] + self.sample[center]) / 2.0 }
                        else { self.sample[center] });
                }
                let Statistic::Quantile(quantile) = self.kind else { unreachable!("quantile after median") };
                Some(linear_quantile(&self.sample, quantile))
            }
            Statistic::Rank => current.map(|value| {
                let below = self.sample.iter().filter(|&&sample| sample < value).count();
                let equal = self.sample.iter().filter(|&&sample| sample == value).count();
                (below as f64 + 0.5 * equal as f64) / denominator
            }),
        }
    }
}

pub(super) fn linear_quantile(ordered: &[f64], quantile: f64) -> f64 {
    let position = (ordered.len() - 1) as f64 * quantile;
    let lower = position.floor() as usize;
    let upper = position.ceil() as usize;
    if lower == upper { return ordered[lower]; }
    let weight = position - lower as f64;
    ordered[lower] * (1.0 - weight) + ordered[upper] * weight
}

pub(super) fn precise_sum(values: impl Iterator<Item = f64>, partials: &mut Vec<f64>) -> f64 {
    partials.clear();
    for mut value in values {
        let mut index = 0;
        for old in 0..partials.len() {
            let mut partial = partials[old];
            if value.abs() < partial.abs() { std::mem::swap(&mut value, &mut partial); }
            let sum = value + partial;
            let residual = partial - (sum - value);
            if residual != 0.0 {
                partials[index] = residual;
                index += 1;
            }
            value = sum;
        }
        partials.truncate(index);
        partials.push(value);
    }
    let mut high = partials.pop().unwrap_or(0.0);
    while let Some(partial) = partials.pop() {
        let sum = high + partial;
        let residual = partial - (sum - high);
        high = sum;
        if residual != 0.0 {
            if partials.last().is_some_and(|next| next.is_sign_positive() == residual.is_sign_positive()) {
                let doubled = residual * 2.0;
                let rounded = high + doubled;
                if rounded - high == doubled { high = rounded; }
            }
            break;
        }
    }
    high
}
