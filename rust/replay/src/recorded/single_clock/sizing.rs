use serde_json::Value;

use crate::{Result, invalid};

use super::super::Side;

#[derive(Clone, Copy, Default)]
pub(super) enum Sizing {
    #[default]
    DefaultQuantity,
    Fixed(f64),
    AssetUnits(f64),
    EquityUnits { threshold: f64, cheap: f64, regular: f64 },
    RiskFraction(f64),
}

impl Sizing {
    pub(super) fn compile(value: &Value, stock: bool) -> Result<Self> {
        let positive = |name: &str| {
            value[name].as_f64().filter(|n| n.is_finite() && *n > 0.0)
                .ok_or_else(|| invalid(format!("invalid frozen Studio sizing field {name}")))
        };
        let units = |name| {
            let quantity = positive(name)?;
            if !stock && quantity.fract() != 0.0 {
                return Err(invalid("RUST_STUDIO_FUTURES_QUANTITY_INVALID"));
            }
            Ok(quantity)
        };
        match value["mode"].as_str() {
            None if value.is_null() => Ok(Self::DefaultQuantity),
            Some("FIXED") => Ok(Self::Fixed(units("fixed")?)),
            Some("AUTO_ASSET") => match value["assetClass"].as_str() {
                Some("future") if !stock => Ok(Self::AssetUnits(units("futureUnits")?)),
                Some("equity" | "etf") if stock => Ok(Self::EquityUnits {
                    threshold: positive("cheapPriceThreshold")?,
                    cheap: units("cheapEquityUnits")?,
                    regular: units("equityUnits")?,
                }),
                _ => Err(invalid("unsupported automatic sizing asset class")),
            },
            Some("RISK_FRACTION") => {
                let fraction = positive("riskFraction")?;
                if fraction > 1.0 {
                    return Err(invalid("invalid frozen risk fraction"));
                }
                Ok(Self::RiskFraction(fraction))
            }
            _ => Err(invalid("unsupported frozen Studio sizing mode")),
        }
    }

    pub(super) fn signal_quantity(self) -> Option<f64> {
        match self {
            Self::Fixed(quantity) => Some(quantity),
            _ => None,
        }
    }

    pub(super) fn varies_at_fill(self) -> bool {
        matches!(self, Self::AssetUnits(_) | Self::EquityUnits { .. } | Self::RiskFraction(_))
    }

    pub(super) fn fill_quantity(
        self, requested: f64, side: Side, price: f64, stop: Option<f64>, point_value: f64, equity: f64,
    ) -> std::result::Result<f64, &'static str> {
        match self {
            Self::DefaultQuantity | Self::Fixed(_) => Ok(requested),
            Self::AssetUnits(quantity) if price.is_finite() && price > 0.0 => Ok(quantity),
            Self::EquityUnits { threshold, cheap, regular } if price.is_finite() && price > 0.0 => {
                Ok(if price < threshold { cheap } else { regular })
            }
            Self::AssetUnits(_) | Self::EquityUnits { .. } => Err("invalid_auto_sizing_price"),
            Self::RiskFraction(fraction) => {
                let distance = stop.map(|stop| (price - stop) * side.direction());
                if !price.is_finite() || !point_value.is_finite() || !equity.is_finite()
                    || distance.is_some_and(|distance| !distance.is_finite())
                {
                    return Err("invalid_risk_sizing_evidence");
                }
                let distance = distance.filter(|distance| *distance != 0.0)
                    .ok_or("risk-budget sizing risk distance is missing")?;
                if distance < 0.0 {
                    return Err("risk-budget sizing risk distance must be positive");
                }
                if equity <= 0.0 {
                    return Err("risk-budget sizing account equity must be positive when fixed risk budget is not set");
                }
                let budget = equity * fraction;
                let per_unit = distance * point_value;
                // Python's float floor division subtracts the remainder before
                // rounding the quotient to an integer.
                let quantity = ((budget - budget % per_unit) / per_unit).round();
                if quantity >= 1.0 { Ok(quantity) } else { Err("risk budget cannot fund one unit") }
            }
        }
    }
}
