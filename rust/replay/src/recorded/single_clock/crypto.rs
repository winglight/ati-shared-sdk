use std::collections::BTreeMap;

use chrono::DateTime;
use serde_json::Value;
use num_bigint::BigInt;
use num_integer::Integer;
use num_traits::ToPrimitive;

use crate::{Result, invalid};

use super::decimal;

/// A fixed-size crypto replay uses integer lots for every partial reduction.
#[derive(Clone, Copy)]
pub(in crate::recorded) struct Market {
    step_units: i128,
    scale: i128,
    minimum_lots: i128,
    pub quantity: f64,
    pub minimum_notional: f64,
    pub perpetual: bool,
    pub multiplier: f64,
}

impl Market {
    pub fn compile(market: &Value, execution: &Value, symbol: &str) -> Result<Option<Self>> {
        if market.is_null() { return Ok(None); }
        let instrument = &market["instrument"];
        let perpetual = instrument["assetClass"] == "CRYPTO_PERPETUAL";
        let unit = if perpetual { "CONTRACTS" } else { "BASE" };
        let prefix = if perpetual { "crypto_future" } else { "crypto_spot" };
        let currency = execution["currency"].as_str().unwrap_or_default();
        if market["schemaVersion"] != "crypto-market.v1" || market["quantityUnit"] != unit
            || !(perpetual && instrument["perpetualContractKind"] == "LINEAR" || instrument["assetClass"] == "CRYPTO_SPOT")
            || instrument["tradingCalendarId"] != "CRYPTO_24X7"
            || instrument["settlementCurrency"] != currency
            || instrument["quoteCurrency"] != currency && !(perpetual && currency == "USDC" && instrument["quoteCurrency"] == "USD")
            || market["marketDataInstrumentId"] != format!("{prefix}.{symbol}")
            || execution["marketSession"] != "CRYPTO_24X7" || execution["allowPyramiding"] == true
            || !(execution["fillModel"]["type"] == "next_bar_open" || execution["fillModel"] == "next_bar_open")
            || ["strategySessionClose", "noOvernightSessionProfile", "researchSessionWindows",
                "dailyExecutionClock", "cashSessionHold", "entryCapacitySpec", "sourceExecutionContract"]
                .iter().any(|field| !execution[field].is_null())
        {
            return Err(invalid("invalid frozen crypto market or execution policy"));
        }
        let multiplier = instrument["contractMultiplier"].as_str().and_then(|value|value.parse::<f64>().ok())
            .filter(|value| value.is_finite() && *value > 0.0 && (perpetual || *value == 1.0))
            .ok_or_else(||invalid("invalid crypto contract multiplier"))?;
        let parse = |field: &Value| field.as_str().and_then(decimal::text_parts)
            .filter(|(units, _)| *units > 0).ok_or_else(|| invalid("invalid spot quantity decimal"));
        let (step_units, scale) = parse(&instrument["quantityStep"])?;
        let (minimum, minimum_scale) = parse(&instrument["minimumQuantity"])?;
        let numerator = minimum.checked_mul(scale).ok_or_else(|| invalid("spot minimum quantity overflow"))?;
        let denominator = step_units.checked_mul(minimum_scale).ok_or_else(|| invalid("spot quantity grid overflow"))?;
        let minimum_lots = (numerator - 1) / denominator + 1;
        let fixed = market["fixedQuantity"].as_str().ok_or_else(|| invalid("missing fixed spot quantity"))?;
        let quantity = fixed.parse::<f64>().map_err(|_| invalid("invalid fixed spot quantity"))?;
        let minimum_notional = if instrument["minimumNotional"].is_null() { 0.0 } else {
            instrument["minimumNotional"].as_str().and_then(|item| item.parse::<f64>().ok())
                .filter(|item| item.is_finite() && *item >= 0.0).ok_or_else(|| invalid("invalid spot minimum notional"))?
        };
        let market_terms = Self {step_units, scale, minimum_lots, quantity, minimum_notional, perpetual, multiplier};
        let exact_lots = market_terms.lots(parse(&market["fixedQuantity"])?);
        if exact_lots.is_none_or(|lots| lots < minimum_lots || lots > (1i128 << 53))
            || decimal::parts(quantity).and_then(|parts| market_terms.lots(parts)) != exact_lots
            || execution["defaultQuantity"].as_f64() != Some(quantity)
            || execution["researchQuantity"]["mode"] != "FIXED"
            || execution["researchQuantity"]["fixed"].as_str() != Some(fixed)
        {
            return Err(invalid("spot replay quantity differs from the signed lot grid"));
        }
        Ok(Some(market_terms))
    }

    fn lots(self, (units, scale): (i128, i128)) -> Option<i128> {
        let numerator = units.checked_mul(self.scale)?;
        let denominator = scale.checked_mul(self.step_units)?;
        (numerator % denominator == 0).then_some(numerator / denominator)
    }

    fn quantity_at(self, lots: i128) -> Option<f64> {
        let units = lots.checked_mul(self.step_units)?;
        decimal::render(units, self.scale).parse().ok()
    }

    pub fn partial(self, quantity: f64, ratio: f64) -> Option<f64> {
        let lots = self.lots(decimal::parts(quantity)?)?;
        let (ratio, scale) = decimal::parts(ratio)?;
        let slice = lots.checked_mul(ratio)? / scale;
        if slice < self.minimum_lots { return Some(0.0); }
        self.quantity_at(slice)
    }

    pub fn remaining(self, opened: f64, filled: f64) -> Option<f64> {
        let opened = self.lots(decimal::parts(opened)?)?;
        let filled = self.lots(decimal::parts(filled)?)?;
        (filled <= opened).then(|| self.quantity_at(opened - filled)).flatten()
    }
}

pub(in crate::recorded) struct PerpetualReplay {
    pub leverage: f64,
    pub maintenance_rate: f64,
    marks: BTreeMap<i64, MarkBar>,
    funding: BTreeMap<i64, (f64, f64)>,
}

pub(in crate::recorded) struct MarkBar {
    pub low: f64,
    pub high: f64,
    pub close: f64,
}

impl PerpetualReplay {
    pub fn compile(request: &Value, market: &Value, width: i64) -> Result<Self> {
        let evidence = &request["execution"]["cryptoPerpetualReplay"];
        let clock = |value: &Value| value.as_str().and_then(|value|DateTime::parse_from_rfc3339(value).ok())
            .filter(|value|value.timestamp_subsec_nanos() == 0).map(|value|value.timestamp())
            .ok_or_else(||invalid("invalid perpetual replay evidence timestamp"));
        let number = |value: &Value| value.as_str().and_then(|value|value.parse::<f64>().ok())
            .filter(|value|value.is_finite()).ok_or_else(||invalid("invalid perpetual replay evidence decimal"));
        let start = clock(&request["startTime"])?;
        let last = clock(&request["endTime"])?;
        let end = last - last.rem_euclid(width) + width;
        let archive_start = clock(&evidence["startTime"])?;
        let archive_end = clock(&evidence["endTimeExclusive"])?;
        if evidence["schemaVersion"] != "crypto-perpetual-replay.v1"
            || evidence["nativeInstrumentId"] != market["nativeInstrumentId"]
            || evidence["settlementCurrency"] != market["instrument"]["settlementCurrency"]
            || evidence["marginModel"] != "isolated_linear"
            || evidence["fundingCoverageComplete"] != true
            || ["markSourceVersionId", "indexSourceVersionId", "fundingSourceVersionId", "marginTierSourceVersionId"]
                .iter().any(|key| evidence[key].as_str().is_none_or(|value|value.trim().is_empty()))
            || archive_start > start || archive_end < end
            || archive_start.rem_euclid(width) != start.rem_euclid(width)
            || archive_end.rem_euclid(width) != end.rem_euclid(width)
        {
            return Err(invalid("crypto perpetual replay requires frozen mark, index, margin tier and funding evidence"));
        }
        if market["instrument"]["quoteCurrency"] != market["instrument"]["settlementCurrency"]
            && evidence["quoteToSettlementPolicy"] != "OKX_LINEAR_STABLECOIN_SETTLEMENT_V1"
        {
            return Err(invalid("mixed quote and settlement perpetual requires its native settlement policy"));
        }
        let leverage = number(&evidence["leverageDecimal"])?;
        let maintenance_rate = number(&evidence["maintenanceMarginRateDecimal"])?;
        if !(1.0..=125.0).contains(&leverage) || !(0.0..1.0/leverage).contains(&maintenance_rate) {
            return Err(invalid("invalid perpetual replay margin terms"));
        }
        let mut marks = BTreeMap::new();
        let bars = evidence["markBars"].as_array().ok_or_else(||invalid("missing perpetual mark/index bars"))?;
        for (sequence, row) in bars.iter().enumerate() {
            let time = clock(&row["startTime"])?;
            let (low, high, close, index) = (number(&row["markLow"])?, number(&row["markHigh"])?,
                number(&row["markClose"])?, number(&row["indexClose"])?);
            if time != archive_start + sequence as i64 * width || time >= archive_end || row["confirmed"] != true
                || low <= 0.0 || !(low..=high).contains(&close) || index <= 0.0 {
                return Err(invalid("perpetual mark and index evidence does not cover the execution grid"));
            }
            marks.insert(time, MarkBar {low, high, close});
        }
        if marks.last_key_value().is_none_or(|(time, _)| *time + width != archive_end) {
            return Err(invalid("perpetual mark and index evidence ends before the last bar"));
        }
        let mut funding = BTreeMap::new();
        for row in evidence["funding"].as_array().ok_or_else(||invalid("missing perpetual funding observations"))? {
            let time = clock(&row["eventTime"])?;
            let availability = clock(&row["availableAt"])?;
            let mark = number(&row["settlementMarkPrice"])?;
            let rate = number(&row["realizedRate"])?;
            if time < archive_start || time > archive_end || availability < time || mark <= 0.0
                || funding.insert(time, (mark, rate)).is_some() {
                return Err(invalid("invalid or duplicated perpetual funding observation"));
            }
        }
        Ok(Self {leverage, maintenance_rate, marks, funding})
    }

    pub fn mark(&self, time: i64) -> Result<&MarkBar> {
        self.marks.get(&time).ok_or_else(||invalid("perpetual mark and index evidence missing for a trading bar"))
    }

    pub fn funding_between(&self, entry: i64, exit: i64, signed_quantity: f64, multiplier: f64, adverse_only: bool) -> Result<i128> {
        self.funding.range((std::ops::Bound::Excluded(entry), std::ops::Bound::Included(exit)))
            .try_fold(0i128, |total, (_, (mark, rate))| {
                let amount = cash_units(&[-signed_quantity, multiplier, *mark, *rate])
                    .ok_or_else(||invalid("perpetual funding amount exceeds fixed precision"))?;
                total.checked_add(if adverse_only {amount.min(0)} else {amount})
                    .ok_or_else(||invalid("perpetual funding total exceeds fixed precision"))
            })
    }
}

const CASH_SCALE: i128 = 1_000_000_000_000_000_000;

fn cash_units(values: &[f64]) -> Option<i128> {
    let mut numerator = BigInt::from(CASH_SCALE);
    let mut denominator = BigInt::from(1);
    for value in values {
        let (units, scale) = decimal::parts(*value)?;
        numerator *= units;
        denominator *= scale;
    }
    let (units, remainder) = numerator.div_mod_floor(&denominator);
    let round_up = &remainder * 2 > denominator || &remainder * 2 == denominator && units.is_odd();
    (units + i32::from(round_up)).to_i128()
}

#[derive(Clone, Copy)]
pub(in crate::recorded) struct Settlement {
    pub gross: i128,
    pub entry_fee: i128,
    pub exit_fee: i128,
}

impl Settlement {
    pub fn new(entry: f64, exit: f64, quantity: f64, multiplier: f64, rate: f64, direction: f64) -> Option<Self> {
        Some(Self {
            gross: cash_units(&[exit, quantity, multiplier])?.checked_sub(cash_units(&[entry, quantity, multiplier])?)?
                .checked_mul(if direction > 0.0 { 1 } else { -1 })?,
            entry_fee: cash_units(&[entry, quantity, multiplier, rate])?,
            exit_fee: cash_units(&[exit, quantity, multiplier, rate])?,
        })
    }

    pub fn rendered(units: i128) -> String { decimal::render(units, CASH_SCALE) }

    pub fn amount(units: i128) -> f64 { units as f64 / CASH_SCALE as f64 }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn half_of_odd_bitcoin_lot_rounds_down_and_preserves_remainder() {
        let spot = Market {step_units:1, scale:100_000_000, minimum_lots:1_000,
            quantity:0.01234567, minimum_notional:5.0, perpetual:false, multiplier:1.0};
        let partial = spot.partial(spot.quantity, 0.5).unwrap();
        assert_eq!(partial, 0.00617283);
        assert_eq!(spot.remaining(spot.quantity, partial), Some(0.00617284));
        assert_eq!(spot.partial(0.00001, 0.5), Some(0.0));
    }
}
