//! Causal rolling volatility checks for historical decision rows.

use std::collections::VecDeque;

use serde_json::{Value, json};

use crate::{Result, indicators::Atr, invalid};

use super::super::Bar;

const THRESHOLDS: [(&str, &str); 5] = [
    ("minAtrPoints", "atr_below_min"),
    ("minRangePoints", "range_below_min"),
    ("minRangeAtr", "range_atr_below_min"),
    ("minBodyAtrRatio", "body_atr_ratio_below_min"),
    ("minDirectionalEfficiency", "directional_efficiency_below_min"),
];

pub(super) struct Gate {
    atr_len: u32,
    lookback: usize,
    thresholds: [Option<f64>; 5],
    atr: Atr,
    current_atr: Option<f64>,
    rows: VecDeque<Bar>,
}

impl Gate {
    pub(super) fn compile(config: &Value, width: i64) -> Result<Option<Self>> {
        if config.as_object().is_none_or(|config| config.keys().any(|key| {
            !matches!(key.as_str(), "enabled" | "atrLen" | "rangeLookback")
                && !THRESHOLDS.iter().any(|(name, _)| key == name)
        })) {
            return Err(invalid("invalid historical volatility range gate configuration"));
        }
        if config["enabled"].is_null() || config["enabled"] == true {
            let period = |name: &str, default: u32, min: u32| -> Result<u32> {
                let value = &config[name];
                let number = value.as_i64().or_else(|| value.as_f64().map(|n| n as i64))
                    .or_else(|| value.as_str().and_then(|text| text.trim().parse().ok()))
                    .unwrap_or(i64::from(default));
                u32::try_from(number.max(i64::from(min))).ok().filter(|period| *period <= 65_536)
                    .ok_or_else(|| invalid("historical volatility range gate period exceeds limit"))
            };
            let atr_len = period("atrLen", 14, 1)?;
            let lookback = period("rangeLookback", 12, 2)? as usize;
            let thresholds = THRESHOLDS.map(|(name, _)| config[name].as_f64()
                .or_else(|| config[name].as_str().and_then(|value| value.trim().parse().ok()))
                .filter(|value| value.is_finite()));
            Ok(Some(Self { atr_len, lookback, thresholds, atr: Atr::new(atr_len, width),
                current_atr: None, rows: VecDeque::new() }))
        } else if config["enabled"] == false {
            Ok(None)
        } else {
            Err(invalid("invalid historical volatility range gate enabled flag"))
        }
    }

    pub(super) fn use_interval(&mut self, interval: i64) {
        self.atr = Atr::new(self.atr_len, interval);
    }

    pub(super) fn observe(&mut self, bar: Bar) {
        self.current_atr = self.atr.update(bar.start, bar.high, bar.low, bar.close);
        if self.rows.len() == self.lookback { self.rows.pop_front(); }
        self.rows.push_back(bar);
    }

    pub(super) fn rejection(&self, index: usize) -> Option<(Vec<&'static str>, Value)> {
        let mut diagnostics = json!({"atrLen":self.atr_len,"rangeLookback":self.lookback,
            "thresholds":THRESHOLDS.iter().zip(self.thresholds).map(|((name, _), value)| (name.to_string(), json!(value)))
                .collect::<serde_json::Map<_, _>>()});
        if index + 1 < self.lookback.max(self.atr_len as usize) {
            return Some((vec!["insufficient_bars"], diagnostics));
        }
        let (high, low, sum) = self.rows.iter().fold((f64::NEG_INFINITY, f64::INFINITY, 0.0), |(high, low, sum), bar|
            (high.max(bar.high), low.min(bar.low), sum + (bar.close - bar.open).abs()));
        let range = high - low;
        let body = sum / self.rows.len() as f64;
        let atr = self.current_atr;
        let range_atr = atr.filter(|atr| *atr != 0.0).map(|atr| range / atr);
        let body_atr = atr.filter(|atr| *atr != 0.0).map(|atr| body / atr);
        let efficiency = (range != 0.0).then(|| {
            let first = self.rows.front().expect("complete volatility window");
            let last = self.rows.back().expect("complete volatility window");
            (last.close - first.close).abs() / range
        });
        let mut reasons = Vec::new();
        if atr.is_none() { reasons.push("atr_unavailable"); }
        for ((_, reason), (actual, minimum)) in THRESHOLDS.into_iter()
            .zip([atr, Some(range), range_atr, body_atr, efficiency].into_iter().zip(self.thresholds))
        {
            if minimum.is_some_and(|minimum| actual.is_none_or(|value| value < minimum)) {
                reasons.push(reason);
            }
        }
        if reasons.is_empty() { return None; }
        diagnostics.as_object_mut().expect("volatility diagnostics").extend([
            ("barIndex".into(), json!(index)), ("atr".into(), json!(atr)),
            ("rangePoints".into(), json!(range)), ("rangeAtr".into(), json!(range_atr)),
            ("avgBody".into(), json!(body)), ("bodyAtrRatio".into(), json!(body_atr)),
            ("directionalEfficiency".into(), json!(efficiency)),
        ]);
        Some((reasons, diagnostics))
    }
}
