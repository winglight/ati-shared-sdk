//! Deterministic execution estimates used in historical Studio reports.

use serde::Deserialize;
use serde_json::{Value, json};

use super::metrics::round;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Calibration {
    sample_count: usize,
    min_samples: usize,
    avg_abs_slippage: f64,
    fill_probability: f64,
    loss_probability: f64,
}

impl Calibration {
    pub(in crate::recorded) fn sample_count(&self) -> usize { self.sample_count }

    pub(in crate::recorded) fn valid(&self) -> bool {
        self.min_samples == 20 && self.sample_count >= self.min_samples
            && self.avg_abs_slippage.is_finite() && self.avg_abs_slippage >= 0.0
            && (0.0..=1.0).contains(&self.fill_probability)
            && (0.0..=1.0).contains(&self.loss_probability)
    }
}

pub(in crate::recorded) struct Estimate {
    pub(in crate::recorded) slippage: f64,
    pub(in crate::recorded) loss_probability: f64,
    pub(in crate::recorded) fill_probability: f64,
    pnl: f64,
}

impl Estimate {
    pub(in crate::recorded) fn new(quantity: f64, entry: f64, mark: f64, calibration: Option<&Calibration>) -> Self {
        let gap = (entry - mark).abs();
        let slippage = calibration.map_or_else(|| round(0.25 + quantity * 0.5 + gap, 2).max(1.0),
            |profile| profile.avg_abs_slippage);
        let volume_term = quantity.min(10.0) * 0.03;
        Self {
            slippage,
            loss_probability: calibration.map_or_else(|| round(0.08 + volume_term + gap * 0.01, 4).min(0.95),
                |profile| profile.loss_probability),
            fill_probability: calibration.map_or_else(|| round(0.98 - volume_term, 4).max(0.05),
                |profile| profile.fill_probability),
            pnl: round((mark - entry) * quantity - slippage, 2),
        }
    }

    pub(in crate::recorded) fn summary(&self) -> Value {
        json!({
            "ev_pnl":self.pnl,
            "p_loss":self.loss_probability,
            "var_95":round(self.pnl-self.slippage*6.0,2),
            "es_95":round(self.pnl-self.slippage*8.0,2),
            "expected_slippage":self.slippage,
            "fill_prob_30s":self.fill_probability,
        })
    }

    pub(in crate::recorded) fn recommendations(&self) -> Value {
        let high = self.loss_probability >= 0.25;
        json!({"exit_urgency":if high {"high"} else {"normal"},"suggested_exec_plan":{
            "plan_type":"time_sliced","slices":if high {1} else {3},"slice_interval_s":if high {3} else {5},
            "order_type":if high {"MARKET"} else {"LIMIT"},"limit_offset_ticks":if high {0} else {1},
            "fallback":{"order_type":"MARKET","after_s":if high {8} else {12}},
        }})
    }

    pub(super) fn preview(&self) -> Value {
        json!({"schemaVersion":"shared-execution-preview.v1","source":"native_sdk_asset_preview",
            "summary":self.summary(),
            "units":{"fill_prob_30s":"RATIO","p_loss":"RATIO","expected_slippage":"ASSET_PREVIEW_MODEL_NATIVE"}})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distinguishes_the_signal_price_from_the_mark() {
        // Output of the frozen shared asset execution model before calibration.
        assert_eq!(Estimate::new(2.0, 100.0, 101.5, None).summary(), json!({
            "ev_pnl":0.25,"p_loss":0.155,"var_95":-16.25,"es_95":-21.75,
            "expected_slippage":2.75,"fill_prob_30s":0.92,
        }));
    }
}
