use std::collections::{BTreeMap, VecDeque};

use chrono::{DateTime, NaiveDate, Timelike};
use chrono_tz::Tz;
use serde::Deserialize;

use crate::{Result, invalid};

use super::technical::linear_quantile;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct RangeParameters {
    window: RollingWindow,
    minimum_periods: usize,
    include_current: bool,
    bounds_mode: BoundsMode,
    lower_inclusive: bool,
    upper_inclusive: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RollingWindow {
    #[serde(rename = "type")]
    kind: String,
    bars: usize,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum BoundsMode {
    CurrentBounds,
    RowAlignedBounds,
}

pub(super) struct InRangeRatio {
    params: RangeParameters,
    rows: VecDeque<[Option<f64>; 3]>,
}

impl InRangeRatio {
    pub(super) fn new(params: RangeParameters) -> Result<Self> {
        if params.window.kind != "rolling_bars" || !(1..=params.window.bars).contains(&params.minimum_periods) {
            return Err(invalid("invalid historical in-range ratio window"));
        }
        Ok(Self { params, rows: VecDeque::new() })
    }

    fn push(&mut self, row: [Option<f64>; 3]) {
        if self.rows.len() == self.params.window.bars { self.rows.pop_front(); }
        self.rows.push_back(row);
    }

    pub(super) fn update(&mut self, current: [Option<f64>; 3]) -> (Option<usize>, usize) {
        let current = current.map(|value| value.filter(|value| value.is_finite()));
        if self.params.include_current { self.push(current); }
        let mut matches = 0;
        let mut samples = 0;
        for &[value, lower, upper] in &self.rows {
            let (lower, upper) = match self.params.bounds_mode {
                BoundsMode::CurrentBounds => (current[1], current[2]),
                BoundsMode::RowAlignedBounds => (lower, upper),
            };
            if let (Some(value), Some(lower), Some(upper)) = (value, lower, upper) {
                samples += 1;
                let above = value > lower || self.params.lower_inclusive && value == lower;
                let below = value < upper || self.params.upper_inclusive && value == upper;
                matches += usize::from(above && below);
            }
        }
        if !self.params.include_current { self.push(current); }
        ((samples >= self.params.minimum_periods).then_some(matches), samples)
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct SessionParameters {
    window: SessionWindow,
    minimum_periods: usize,
    include_current: bool,
    quantile: f64,
    interpolation: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SessionWindow {
    #[serde(rename = "type")]
    kind: String,
    sessions: usize,
    session_timezone: String,
    bucket_minutes: u32,
}

pub(super) struct SessionQuantile {
    params: SessionParameters,
    timezone: Tz,
    buckets: BTreeMap<u32, VecDeque<(NaiveDate, f64)>>,
    sample: Vec<f64>,
}

impl SessionQuantile {
    pub(super) fn new(params: SessionParameters) -> Result<Self> {
        let window = &params.window;
        if window.kind != "session_time" || window.bucket_minutes == 0 || 1440 % window.bucket_minutes != 0
            || !(1..=window.sessions).contains(&params.minimum_periods) || !(0.0..=1.0).contains(&params.quantile)
            || params.interpolation != "linear"
        {
            return Err(invalid("invalid historical session quantile window"));
        }
        let timezone = window.session_timezone.trim().parse().map_err(|_| invalid("invalid session quantile timezone"))?;
        Ok(Self { params, timezone, buckets: BTreeMap::new(), sample: Vec::new() })
    }

    pub(super) fn update(&mut self, timestamp: i64, value: Option<f64>) -> Result<Option<f64>> {
        let local = DateTime::from_timestamp(timestamp, 0).ok_or_else(|| invalid("invalid session quantile timestamp"))?
            .with_timezone(&self.timezone);
        let bucket = (local.hour() * 60 + local.minute()) / self.params.window.bucket_minutes;
        let rows = self.buckets.entry(bucket).or_default();
        let push = |rows: &mut VecDeque<(NaiveDate, f64)>| {
            if let Some(value) = value.filter(|value| value.is_finite()) {
                let day = local.date_naive();
                if let Some(last) = rows.back_mut().filter(|last| last.0 == day) {
                    last.1 = value;
                } else {
                    if rows.len() == self.params.window.sessions { rows.pop_front(); }
                    rows.push_back((day, value));
                }
            }
        };
        if self.params.include_current { push(rows); }
        let result = (rows.len() >= self.params.minimum_periods).then(|| {
            self.sample.clear();
            self.sample.extend(rows.iter().map(|(_, value)| *value));
            self.sample.sort_by(|a, b| a.partial_cmp(b).expect("finite samples"));
            linear_quantile(&self.sample, self.params.quantile)
        });
        if !self.params.include_current { push(rows); }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn range_ratio_counts_only_observations_with_bounds() {
        let mut kernel = InRangeRatio::new(serde_json::from_value(json!({
            "window":{"type":"rolling_bars","bars":2},"minimumPeriods":2,"includeCurrent":true,
            "boundsMode":"row_aligned_bounds","lowerInclusive":true,"upperInclusive":false,
        })).unwrap()).unwrap();
        assert_eq!(kernel.update([Some(10.0), None, Some(12.0)]), (None, 0));
        assert_eq!(kernel.update([Some(11.0), Some(11.0), Some(12.0)]), (None, 1));
        assert_eq!(kernel.update([Some(12.0), Some(10.0), Some(12.0)]), (Some(1), 2));
        assert_eq!(kernel.update([Some(13.0), Some(12.0), Some(14.0)]), (Some(1), 2));
    }

    #[test]
    fn session_quantile_excludes_current_observation_and_tracks_local_buckets_through_dst() {
        let mut kernel = SessionQuantile::new(serde_json::from_value(json!({
            "window":{"type":"session_time","sessions":2,"sessionTimezone":"America/New_York","bucketMinutes":5},
            "minimumPeriods":2,"includeCurrent":false,"quantile":0.5,"interpolation":"linear",
        })).unwrap()).unwrap();
        let time = |stamp| DateTime::parse_from_rfc3339(stamp).unwrap().timestamp();
        assert_eq!(kernel.update(time("2025-03-06T14:30:00Z"), Some(2.0)).unwrap(), None);
        assert_eq!(kernel.update(time("2025-03-07T14:30:00Z"), Some(6.0)).unwrap(), None);
        assert_eq!(kernel.update(time("2025-03-10T13:30:00Z"), Some(8.0)).unwrap(), Some(4.0));
        assert_eq!(kernel.update(time("2025-03-10T13:35:00Z"), Some(20.0)).unwrap(), None);
        assert_eq!(kernel.update(time("2025-03-11T13:30:00Z"), None).unwrap(), Some(7.0));
    }
}
