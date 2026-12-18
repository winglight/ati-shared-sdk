use serde::Deserialize;
use serde_json::Value;

use crate::{Result, invalid};
use super::super::{Side, ledger::quantize};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Protection {
    high_reference: String,
    low_reference: String,
    target_below_range_points: f64,
    target_range_multiple: f64,
    pub(super) activation_profit_points: f64,
    pub(super) atr_period: u32,
    atr_multiple: f64,
}

impl Protection {
    pub(super) fn compile(value: &Value) -> Result<Option<Self>> {
        if value.is_null() {
            return Ok(None);
        }
        let policy: Self = serde_json::from_value(value.clone())
            .map_err(|_| invalid("invalid opening range protection contract"))?;
        let valid_reference = |name: &str| {
            !name.is_empty() && name.len() <= 80 && name.bytes().enumerate()
                .all(|(index, value)| value == b'_' || value.is_ascii_alphabetic()
                    || (index > 0 && value.is_ascii_digit()))
        };
        if !valid_reference(&policy.high_reference) || !valid_reference(&policy.low_reference)
            || policy.high_reference == policy.low_reference || !(1..=1000).contains(&policy.atr_period)
            || [policy.target_below_range_points, policy.target_range_multiple, policy.activation_profit_points,
                policy.atr_multiple].into_iter().any(|value| !value.is_finite() || value <= 0.0)
        {
            return Err(invalid("invalid opening range protection contract"));
        }
        Ok(Some(policy))
    }

    pub(super) fn prices(&self, source: &Value, side: Side) -> Option<(f64, Option<f64>)> {
        let high = source[&self.high_reference].as_f64()?;
        let low = source[&self.low_reference].as_f64()?;
        let width = high - low;
        if !width.is_finite() || width <= 0.0 {
            return None;
        }
        let (stop, outer) = if side == Side::Long { (low, high) } else { (high, low) };
        let target = if width < self.target_below_range_points {
            let price = outer + side.direction() * width * self.target_range_multiple;
            if !price.is_finite() {
                return None;
            }
            Some(price)
        } else {
            None
        };
        Some((stop, target))
    }

    pub(super) fn ratchet(&self, side: Side, entry: f64, previous: f64, close: f64,
                          atr: Option<f64>, tick: f64) -> f64 {
        let direction = side.direction();
        let anchor = atr.map_or(entry, |atr| close - direction * atr * self.atr_multiple);
        let candidate = quantize(anchor, tick, side == Side::Short);
        [previous, entry, candidate].into_iter().filter(|value| value.is_finite())
            .max_by(|left, right| (left * direction).total_cmp(&(right * direction)))
            .expect("opening range entry and standing stop are finite")
    }
}
