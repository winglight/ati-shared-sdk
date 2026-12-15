use serde_json::Value;

use crate::{Result, invalid};

use super::decimal;

#[derive(Clone, Copy)]
pub(in crate::recorded) enum StockFees {
    Fixed { unit: f64, multiplier: f64 },
    Share { versioned: bool, multiplier: f64 },
    Alpaca { multiplier: f64 },
    Notional { rate: f64, point_value: f64 },
}

impl StockFees {
    pub(super) fn compile(execution: &Value, multiplier: f64) -> Result<Self> {
        let fixed = |unit: f64| Self::Fixed { unit: unit.max(0.0), multiplier };
        if let Some(unit) = execution["commissionPerContract"].as_f64() {
            return Ok(fixed(unit));
        }
        let profile = execution["feeProfileId"].as_str().unwrap_or_default();
        match profile {
            "fee_profile.alpaca_us_equity_paper.2026_06" => return Ok(Self::Alpaca { multiplier }),
            "fee_profile.ibkr_default.v1" | "fee_profile.ibkr_default.v2" => return Ok(Self::Share { versioned: true, multiplier }),
            "" => {}
            _ => return Err(invalid("RUST_STUDIO_STOCK_FEE_PROFILE_UNSUPPORTED")),
        }
        let model = execution["commissionModel"].as_str().unwrap_or_default().trim().to_ascii_lowercase();
        match model.as_str() {
            "" | "none" | "zero" | "no_commission" => Ok(fixed(0.0)),
            "ibkr" | "ibkr_default" | "interactive_brokers" => Ok(Self::Share { versioned: false, multiplier }),
            _ => model.strip_prefix("fixed:").and_then(|rate|rate.trim().parse::<f64>().ok())
                .filter(|rate|rate.is_finite()).map(fixed).ok_or_else(|| invalid("RUST_STUDIO_COMMISSION_MODEL_UNSUPPORTED")),
        }
    }

    pub(super) fn side(self, shares: f64, price: Option<f64>, sell: bool) -> f64 {
        match self {
            Self::Fixed {unit, multiplier} => shares * unit * multiplier,
            Self::Share {versioned, multiplier} => {
                let minimum = (shares * 0.005).max(1.0);
                let limit = price.filter(|price| *price > 0.0)
                    .map(|price| shares * price * 0.01);
                let base = if versioned {
                    let capped = minimum.min(limit.unwrap_or(shares * 0.01));
                    (capped * 100_000_000.0).round() / 100_000_000.0
                } else {
                    minimum.min(limit.unwrap_or(f64::INFINITY))
                };
                base * multiplier
            }
            Self::Alpaca {multiplier} if sell => {
                let price = price.filter(|price| *price > 0.0).unwrap_or(1.0);
                // The frozen schedule rounds each regulatory charge up to cents.
                let assessment = fee_cents(shares, price, 206, 100_000);
                let transaction = fee_cents(shares, 1.0, 195, 10_000).min(979.0);
                (assessment + transaction) / 100.0 * multiplier
            }
            Self::Alpaca {..} => 0.0,
            Self::Notional {rate, point_value} => (shares * point_value) * price.unwrap_or_default() * rate,
        }
    }

    pub(in crate::recorded) fn settlement(self, total: f64, slice: f64, entry: f64, exit: f64) -> f64 {
        let (entry, exit) = self.settlement_fees(total, slice, entry, exit);
        entry + exit
    }

    pub(in crate::recorded) fn settlement_fees(self, total: f64, slice: f64, entry: f64, exit: f64) -> (f64, f64) {
        (self.side(total, Some(entry), false) * slice / total, self.side(slice, Some(exit), true))
    }

    pub(super) fn round_trip(self, shares: f64, entry: Option<f64>, exit: Option<f64>) -> f64 {
        self.side(shares, entry, false) + self.side(shares, exit, true)
    }
}

fn fee_cents(shares: f64, price: f64, rate: u128, divisor: u128) -> f64 {
    let scaled = (shares * price * rate as f64) / divisor as f64;
    let near_integer = (scaled - scaled.round()).abs() <= f64::EPSILON * scaled.abs() * 4.0;
    if near_integer {
        // The Python fee registry uses the shortest decimal quantities and prices.
        let exact = || {
            let (price_units, price_scale) = decimal::parts(price)?;
            let (share_units, share_scale) = decimal::parts(shares)?;
            let numerator = (price_units as u128).checked_mul(share_units as u128)?.checked_mul(rate)?;
            let denominator = divisor.checked_mul(price_scale as u128)?.checked_mul(share_scale as u128)?;
            Some(numerator.div_ceil(denominator) as f64)
        };
        if let Some(cents) = exact() {
            return cents;
        }
    }
    scaled.ceil()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn regulatory_fees_round_each_side_component_using_decimal_prices() {
        let fees = StockFees::Alpaca {multiplier:1.0};
        assert_eq!(fees.round_trip(100.0,Some(200.0),Some(250.0)), 0.54);
        assert_eq!(fee_cents(10_000.0, 100.0, 206, 100_000), 2_060.0);
        assert_eq!(fee_cents(10_000.0, 100.00000000000001, 206, 100_000), 2_061.0);
        assert_eq!(fee_cents(10_000.0, 99.99999999999999, 206, 100_000), 2_060.0);
        assert_eq!(fee_cents(1000.25, 4000.0, 206, 100_000), 8_243.0);
    }
}
