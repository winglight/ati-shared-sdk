//! Rolling price distribution on independently admitted anchor and detail bars.

use std::{collections::{BTreeMap, BTreeSet, VecDeque}, sync::Arc};

use chrono::{DateTime, SecondsFormat};
use serde::Deserialize;

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{Bar, Clock, ScalarValue, asof::{Source, source_identity}, feature_decimal::Decimal, technical::precise_sum, timeframe_width};
use super::super::DATABENTO_TRADE_BARS;

const PRECISION: i32 = 28;
const MAX_ACTIVE_BINS: usize = 4096;
const MAX_DENSE_CELLS: usize = 20_000_000;

const METRICS: [&str; 18] = [
    "poc", "vah", "val", "profileHigh", "profileLow", "totalVolume", "pocVolume",
    "pocVolumeShare", "valueAreaVolume", "valueAreaWidth", "weightedMeanPrice",
    "weightedStdPrice", "upperVolumeShare", "lowerVolumeShare", "insideValueArea",
    "distanceToPoc", "distanceToVah", "distanceToVal",
];

const DIAGNOSTICS: [&str; 7] = [
    "end", "eventTime", "availableAt", "profileReady", "profileQuality",
    "profileObservationCount", "distributionCoverageRatio",
];

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    distribution_input_mode: String,
    price_binning: Binning,
    window: Window,
    allocation: Allocation,
    value_area: ValueArea,
    outputs: Vec<String>,
    artifact_policy: Artifact,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Binning {
    mode: String,
    tick_size_decimal: String,
    ticks_per_bin: i64,
    alignment: String,
    level_price_convention: String,
    off_grid_price_policy: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Window {
    #[serde(rename = "type")]
    kind: String,
    bars: usize,
    minimum_periods: usize,
    include_current_anchor_bar: bool,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
enum AllocationMode {
    UniformRange,
    Close,
    TypicalPrice,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Allocation {
    mode: AllocationMode,
    coverage_policy: String,
    minimum_coverage_ratio: f64,
    volume_reconciliation_tolerance_pct: f64,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ValueArea {
    enabled: bool,
    percentage: f64,
    method: String,
    poc_tie_break: String,
    expansion_tie_break: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Artifact {
    mode: String,
}

type Bins = BTreeMap<i64, f64>;

struct Distribution<'a> {
    source: Source<'a>,
    width: i64,
    rows: Arc<[Bar]>,
    position: usize,
}

pub(super) struct Profile<'a> {
    anchor_width: i64,
    tick: Decimal,
    ticks_per_bin: i64,
    bin_width: Decimal,
    window: Window,
    allocation: Allocation,
    target: f64,
    outputs: Vec<usize>,
    columns: Vec<String>,
    quality: &'static str,
    distribution: Option<Distribution<'a>>,
    previous: Option<(f64, Bins)>,
    window_buckets: VecDeque<(f64, Bins)>,
    active: Bins,
    centers: Bins,
    partials: Vec<f64>,
}

fn series<'a>(graph: &WorkflowGraph<'a>, node: &str, port: &str) -> Result<(&'a str, Source<'a>)> {
    let source = graph.single_input(node, port)?;
    let edge = graph.incoming(node).iter().find(|edge| edge["toInputKey"] == port).expect("validated profile input");
    if edge["fromPath"] != "$.data.bars" || !edge["toInputAlias"].is_null() || !edge["when"].is_null()
        || !edge["toInputHandle"].is_null() || graph.node_type(source) != "source.market_bars"
        || graph.node(source)["enabled"] != true || !graph.incoming(source).is_empty()
    {
        return Err(invalid("volume profile requires a native market bars stream"));
    }
    Ok((source, source_identity(&graph.node(source)["config"])?))
}

fn decimal(value: f64) -> Result<Decimal> {
    value.to_string().parse().map_err(|_| invalid("volume_profile_price_invalid"))
}

fn complete_databento_trade_distribution(anchor: Bar, members: &[Bar]) -> bool {
    let (Some(first), Some(last)) = (members.first(), members.last()) else { return false; };
    const EXACT_INTEGER_LIMIT: f64 = 9_007_199_254_740_992.0;
    let traded_volume = |volume: f64| {
        volume > 0.0 && volume <= EXACT_INTEGER_LIMIT && volume.fract() == 0.0
    };
    // Missing a minute label is allowed only for the verified trade-only
    // archive when every contract and all four prices reconcile exactly.
    anchor.source_flags & DATABENTO_TRADE_BARS != 0
        && anchor.end == anchor.start + 300 && anchor.start.rem_euclid(300) == 0
        && traded_volume(anchor.volume)
        && members.iter().all(|bar| {
            bar.source_flags & DATABENTO_TRADE_BARS != 0 && traded_volume(bar.volume)
                && bar.start >= anchor.start && bar.start.rem_euclid(60) == 0
                && bar.end == bar.start + 60 && bar.end <= anchor.end
        })
        && members.windows(2).all(|pair| pair[0].start < pair[1].start)
        && first.open == anchor.open && last.close == anchor.close
        && members.iter().map(|bar| bar.high).reduce(f64::max) == Some(anchor.high)
        && members.iter().map(|bar| bar.low).reduce(f64::min) == Some(anchor.low)
        && members.iter().map(|bar| bar.volume as u64).sum::<u64>() == anchor.volume as u64
}

impl<'a> Profile<'a> {
    pub(super) fn compile(graph: &WorkflowGraph<'a>, node: &'a str) -> Result<(&'a str, Option<&'a str>, Self)> {
        let config: Config = serde_json::from_value(graph.node(node)["config"].clone())?;
        let binning = config.price_binning;
        let tick: Decimal = binning.tick_size_decimal.parse().map_err(|_| invalid("volume_profile_tick_size_invalid"))?;
        if config.version != "volume_profile.v1" || binning.mode != "ticks" || !tick.is_positive()
            || binning.alignment != "instrument_tick_grid" || binning.level_price_convention != "bin_center"
            || binning.off_grid_price_policy != "error" || binning.ticks_per_bin < 1
            || !matches!(config.artifact_policy.mode.as_str(), "none" | "latest")
        {
            return Err(invalid("volume_profile_config_invalid"));
        }
        let window = config.window;
        let allocation = config.allocation;
        let area = config.value_area;
        if window.kind != "rolling_bars" || window.minimum_periods == 0 || window.minimum_periods > window.bars
            || allocation.coverage_policy != "require_complete" || !(0.0..=1.0).contains(&allocation.minimum_coverage_ratio)
            || allocation.volume_reconciliation_tolerance_pct < 0.0 || !area.enabled
            || !(0.0 < area.percentage && area.percentage <= 1.0) || area.method != "contiguous_from_poc"
            || area.poc_tie_break != "closest_to_weighted_mean_then_lower" || area.expansion_tie_break != "include_both"
        {
            return Err(invalid("volume_profile_config_invalid"));
        }
        let columns = config.outputs;
        let mut seen = BTreeSet::new();
        let outputs = columns.iter().map(|name| {
            if !seen.insert(name) { return Err(invalid("volume_profile_output_invalid")); }
            METRICS.iter().position(|field| *field == name).ok_or_else(|| invalid("volume_profile_output_invalid"))
        }).collect::<Result<Vec<_>>>()?;
        if outputs.is_empty() {
            return Err(invalid("volume_profile_output_invalid"));
        }
        let (anchor, identity) = series(graph, node, "anchorBars")?;
        let anchor_width = timeframe_width(identity.1).unwrap();
        let (detail, distribution) = match config.distribution_input_mode.as_str() {
            "anchor_bars" if graph.incoming(node).len() == 1 => (None, None),
            "distribution_bars" if graph.incoming(node).len() == 2 => {
                let (detail, source) = series(graph, node, "distributionBars")?;
                let width = timeframe_width(source.1).unwrap();
                if identity.0 != source.0 || width >= anchor_width || anchor_width % width != 0 {
                    return Err(invalid("volume_profile_timeframe_or_symbol_invalid"));
                }
                (Some(detail), Some(Distribution { source, width, rows: Arc::from([]), position: 0 }))
            }
            _ => return Err(invalid("volume_profile_input_mode_mismatch")),
        };
        let quality = match allocation.mode {
            AllocationMode::UniformRange if distribution.is_some() => "APPROX_INTRABAR",
            AllocationMode::UniformRange => "APPROX_BAR_RANGE",
            AllocationMode::Close => "APPROX_CLOSE",
            AllocationMode::TypicalPrice => "APPROX_TYPICAL_PRICE",
        };
        let bin_width = tick.multiply(&Decimal::from(binning.ticks_per_bin as usize), PRECISION);
        Ok((anchor, detail, Self {
            anchor_width, tick, ticks_per_bin: binning.ticks_per_bin, bin_width, window, allocation,
            target: area.percentage, outputs, columns, quality, distribution, previous: None,
            window_buckets: VecDeque::new(), active: BTreeMap::new(), centers: BTreeMap::new(), partials: Vec::new(),
        }))
    }

    pub(super) fn columns(&self) -> impl Iterator<Item = &str> {
        DIAGNOSTICS.into_iter().chain(self.columns.iter().map(String::as_str))
    }

    pub(super) fn source(&self) -> Option<Source<'a>> {
        self.distribution.as_ref().map(|distribution| distribution.source)
    }

    pub(super) fn bind_source(&mut self, source: Source<'_>, rows: &Arc<[Bar]>) {
        if let Some(distribution) = &mut self.distribution && distribution.source == source {
            distribution.rows = Arc::clone(rows);
        }
    }

    fn bin(&self, price: f64) -> Result<i64> {
        let ticks = decimal(price)?.divide(&self.tick, PRECISION);
        ticks.integral_i64().map(|number| number.div_euclid(self.ticks_per_bin))
            .ok_or_else(|| invalid("volume_profile_price_off_grid"))
    }

    fn center(&self, bin: i64) -> Result<f64> {
        let doubled_ticks = i128::from(bin) * i128::from(self.ticks_per_bin) * 2 + i128::from(self.ticks_per_bin) - 1;
        let doubled: Decimal = doubled_ticks.to_string().parse().map_err(|_| invalid("volume_profile_price_invalid"))?;
        let price = doubled.divide(&Decimal::from(2), PRECISION).multiply(&self.tick, PRECISION);
        price.text().parse::<f64>().ok().filter(|value| value.is_finite())
            .ok_or_else(|| invalid("volume_profile_price_invalid"))
    }

    fn contribution(&self, bar: Bar) -> Result<Bins> {
        self.bin(bar.open)?;
        let low = self.bin(bar.low)?;
        let high = self.bin(bar.high)?;
        let close = self.bin(bar.close)?;
        if high < low || bar.volume < 0.0 {
            return Err(invalid("volume_profile_bar_invalid"));
        }
        match self.allocation.mode {
            AllocationMode::Close => Ok(BTreeMap::from([(close, bar.volume)])),
            AllocationMode::UniformRange => {
                let count = high.abs_diff(low).checked_add(1).filter(|count| *count <= MAX_ACTIVE_BINS as u64)
                    .ok_or_else(|| invalid("volume_profile_bin_limit_exceeded"))?;
                let share = bar.volume / count as f64;
                Ok((low..=high).map(|bin| (bin, share)).collect())
            }
            AllocationMode::TypicalPrice => {
                let ratio = decimal(bar.high)?.add(&decimal(bar.low)?, PRECISION)
                    .add(&decimal(bar.close)?, PRECISION).divide(&Decimal::from(3), PRECISION)
                    .divide(&self.bin_width, PRECISION);
                let bin = ratio.floor_i64().ok_or_else(|| invalid("volume_profile_price_invalid"))?;
                Ok(BTreeMap::from([(bin, bar.volume)]))
            }
        }
    }

    fn bucket(&mut self, anchor: Bar) -> Result<(f64, Bins)> {
        let Some(distribution) = &mut self.distribution else {
            return Ok((1.0, self.contribution(anchor)?));
        };
        let start = anchor.end - self.anchor_width;
        let first = distribution.rows.first().ok_or_else(|| invalid("volume_profile_distribution_missing"))?.start;
        while distribution.rows.get(distribution.position).is_some_and(|row| row.end <= start) {
            distribution.position += 1;
        }
        let lower = distribution.position;
        while distribution.rows.get(distribution.position).is_some_and(|row| row.end <= anchor.end) {
            distribution.position += 1;
        }
        let bars = Arc::clone(&distribution.rows);
        let members = &bars[lower..distribution.position];
        let expected = self.anchor_width / distribution.width;
        let mut coverage = members.len() as f64 / expected as f64;
        if start < first {
            return Ok((coverage, BTreeMap::new()));
        }
        if members.len() < expected as usize && self.anchor_width == 300 && distribution.width == 60
            && complete_databento_trade_distribution(anchor, members) {
            coverage = 1.0;
        }
        if coverage + 1e-12 < self.allocation.minimum_coverage_ratio {
            return Err(invalid("volume_profile_distribution_incomplete"));
        }
        if anchor.volume < 0.0 || members.iter().any(|row| row.volume < 0.0) {
            return Err(invalid("volume_profile_volume_invalid"));
        }
        let member_volume = precise_sum(members.iter().map(|row| row.volume), &mut self.partials);
        if (member_volume - anchor.volume).abs() / anchor.volume.abs().max(1e-12) * 100.0
            > self.allocation.volume_reconciliation_tolerance_pct + 1e-12
        {
            return Err(invalid(format!("volume_profile_volume_mismatch at {}: anchor volume {}, detail volume {}",
                anchor.start, anchor.volume, member_volume)));
        }
        let mut bucket = BTreeMap::new();
        for &bar in members {
            for (bin, volume) in self.contribution(bar)? {
                if volume > 0.0 {
                    *bucket.entry(bin).or_insert(0.0) += volume;
                }
            }
        }
        Ok((coverage, bucket))
    }

    fn advance(&mut self, bucket: (f64, Bins)) {
        for (&bin, volume) in &bucket.1 {
            *self.active.entry(bin).or_insert(0.0) += volume;
        }
        self.window_buckets.push_back(bucket);
        if self.window_buckets.len() > self.window.bars {
            let (_, stale) = self.window_buckets.pop_front().expect("nonempty profile");
            for (bin, volume) in stale {
                let Some(current) = self.active.get_mut(&bin) else { continue };
                let tolerance = (current.next_up() - *current).max(volume.next_up() - volume).max(1e-12) * 8.0;
                *current -= volume;
                if *current <= tolerance {
                    self.active.remove(&bin);
                }
            }
        }
    }

    fn metrics(&mut self, close: f64) -> Result<Option<[ScalarValue; METRICS.len()]>> {
        let positive: Vec<_> = self.active.iter().filter(|(_, value)| **value > 0.0)
            .map(|(&bin, &value)| (bin, value)).collect();
        let Some(&(low, _)) = positive.first() else { return Ok(None) };
        let high = positive.last().unwrap().0;
        let total = precise_sum(positive.iter().map(|(_, volume)| *volume), &mut self.partials);
        let mut centers = Vec::with_capacity(positive.len());
        for &(bin, volume) in &positive {
            let center = match self.centers.get(&bin) {
                Some(&center) => center,
                None => {
                    let center = self.center(bin)?;
                    self.centers.insert(bin, center);
                    center
                }
            };
            centers.push((bin, center, volume));
        }
        let mean = precise_sum(centers.iter().map(|(_, center, volume)| center * volume), &mut self.partials) / total;
        let max_volume = positive.iter().map(|(_, volume)| *volume).fold(0.0, f64::max);
        let tolerance = (total.abs() * 1e-12).max(1e-12);
        let &(poc, poc_center, poc_volume) = centers.iter()
            .filter(|(_, _, volume)| (volume - max_volume).abs() <= tolerance)
            .min_by(|left, right| (left.1 - mean).abs().total_cmp(&(right.1 - mean).abs()).then(left.0.cmp(&right.0)))
            .expect("nonempty profile maximum");
        let (mut val, mut vah) = (poc, poc);
        let mut included = poc_volume;
        let mut neighbors = (poc.checked_sub(1), poc.checked_add(1));
        while included + tolerance < total * self.target {
            let left = neighbors.0.filter(|bin| *bin >= low)
                .map(|bin| (bin, self.active.get(&bin).copied().unwrap_or(0.0)));
            let right = neighbors.1.filter(|bin| *bin <= high)
                .map(|bin| (bin, self.active.get(&bin).copied().unwrap_or(0.0)));
            match (left, right) {
                (None, None) => break,
                (Some((l, 0.0)), Some((r, 0.0))) => {
                    // Both sides would expand together until reaching a nonempty bin.
                    let left_bin = *self.active.range(..l).rev().find(|(_, volume)| **volume > 0.0)
                        .expect("lowest positive bin bounds the left side").0;
                    let right_bin = *self.active.range((std::ops::Bound::Excluded(r), std::ops::Bound::Unbounded))
                        .find(|(_, volume)| **volume > 0.0)
                        .expect("highest positive bin bounds the right side").0;
                    let empty = i128::from(l.abs_diff(left_bin).min(r.abs_diff(right_bin)));
                    val = (i128::from(l) - empty + 1) as i64;
                    vah = (i128::from(r) + empty - 1) as i64;
                    neighbors = (val.checked_sub(1), vah.checked_add(1));
                }
                (Some((l, lv)), Some((r, rv))) if (lv - rv).abs() <= tolerance => {
                    val = l;
                    vah = r;
                    included += lv + rv;
                    neighbors = (l.checked_sub(1), r.checked_add(1));
                }
                (Some((l, lv)), right) if right.is_none_or(|(_, rv)| lv > rv) => {
                    val = l;
                    included += lv;
                    neighbors.0 = l.checked_sub(1);
                }
                (_, Some((r, rv))) => {
                    vah = r;
                    included += rv;
                    neighbors.1 = r.checked_add(1);
                }
                _ => unreachable!("at least one price bin is available"),
            }
        }
        let val_center = self.center(val)?;
        let vah_center = self.center(vah)?;
        let double = |value: &Decimal| value.text().parse::<f64>().map_err(|_| invalid("volume_profile_price_invalid"));
        let bins = vah.abs_diff(val).checked_add(1).ok_or_else(|| invalid("volume_profile_bin_limit_exceeded"))?;
        let value_width = double(&Decimal::from(bins as usize).multiply(&self.bin_width, PRECISION))?;
        let deviation = precise_sum(centers.iter().map(|(_, center, volume)| volume * (center - mean).powi(2)),
            &mut self.partials) / total;
        let upper = precise_sum(self.active.range((std::ops::Bound::Excluded(poc), std::ops::Bound::Unbounded))
            .map(|(_, volume)| *volume), &mut self.partials);
        let lower = precise_sum(self.active.range(..poc).map(|(_, volume)| *volume), &mut self.partials);
        let area = precise_sum(self.active.range(val..=vah).map(|(_, volume)| *volume), &mut self.partials);
        let close_bin = self.bin(close)?;
        let n = ScalarValue::Number;
        Ok(Some([
            n(poc_center), n(vah_center), n(val_center), n(self.center(high)?), n(self.center(low)?), n(total),
            n(poc_volume), n(poc_volume / total), n(area), n(value_width), n(mean), n(deviation.max(0.0).sqrt()),
            n(upper / total), n(lower / total), ScalarValue::Bool((val..=vah).contains(&close_bin)),
            n(close - poc_center), n(close - vah_center), n(close - val_center),
        ]))
    }

    pub(super) fn step(&mut self, row: &mut Vec<ScalarValue>, bar: Bar, clock: &Clock<'_>) -> Result<()> {
        let bucket = self.bucket(bar)?;
        if self.window.include_current_anchor_bar {
            self.advance(bucket);
        } else if let Some(windowed) = self.previous.replace(bucket) {
            self.advance(windowed);
        }
        let count = self.window_buckets.len();
        let minimum_coverage = self.window_buckets.iter().map(|(coverage, _)| *coverage).reduce(f64::min);
        let ready = count >= self.window.minimum_periods
            && minimum_coverage.is_some_and(|coverage| coverage + 1e-12 >= self.allocation.minimum_coverage_ratio);
        let metrics = if ready {
            if self.active.len() > MAX_ACTIVE_BINS || self.active.len().saturating_mul(count) > MAX_DENSE_CELLS {
                return Err(invalid("volume_profile_bin_limit_exceeded"));
            }
            self.metrics(bar.close)?
        } else { None };
        let end = DateTime::from_timestamp(bar.end, 0).ok_or_else(|| invalid("volume_profile_end_invalid"))?
            .to_rfc3339_opts(SecondsFormat::Secs, false);
        row.extend([
            ScalarValue::Text(end.clone()), ScalarValue::Text(clock.signal_timestamp.clone()), ScalarValue::Text(end),
            ScalarValue::Bool(metrics.is_some()), ScalarValue::Text(self.quality.to_owned()),
            ScalarValue::Integer(count as i64), minimum_coverage.map_or(ScalarValue::Null, ScalarValue::Number),
        ]);
        for &slot in &self.outputs {
            row.push(metrics.as_ref().map_or(ScalarValue::Null, |values| values[slot].clone()));
        }
        Ok(())
    }
}
