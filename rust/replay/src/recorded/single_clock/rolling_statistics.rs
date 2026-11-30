use std::collections::VecDeque;

use serde::Deserialize;
use serde_json::Value;

use crate::{Result, invalid};

use super::{ScalarValue, feature_decimal::Decimal};

const PRECISION: i32 = 34;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    value_field: Option<String>,
    window: usize,
    minimum_periods: Option<usize>,
}

pub(super) struct RollingStatistics {
    slot: usize,
    window: usize,
    minimum_periods: usize,
    observations: VecDeque<Option<Decimal>>,
}

impl RollingStatistics {
    pub(super) fn compile(value: &Value, names: &mut Vec<String>) -> Result<Self> {
        let config: Config = serde_json::from_value(value.clone())?;
        if config.version != "feature_rolling_statistics.v1" {
            return Err(invalid("rolling_statistics_version_unsupported"));
        }
        let minimum_periods = config.minimum_periods.unwrap_or(config.window);
        if minimum_periods < 2 || minimum_periods > config.window {
            return Err(invalid("rolling_statistics_window_invalid"));
        }
        let field = config.value_field.as_deref().unwrap_or("spreadDecimal");
        let slot = names.iter().position(|name| name == field)
            .ok_or_else(|| invalid(format!("unknown rolling statistics field {field}")))?;
        for name in ["rollingWindowCount", "rollingMeanDecimal", "rollingStdDevDecimal", "zScoreDecimal"] {
            if names.iter().any(|field| field == name) {
                return Err(invalid(format!("duplicate rolling statistics field {name}")));
            }
            names.push(name.to_owned());
        }
        Ok(Self { slot, window: config.window, minimum_periods, observations: VecDeque::new() })
    }

    pub(super) fn step(&mut self, row: &mut Vec<ScalarValue>) -> Result<()> {
        let invalid_value = || invalid("rolling_statistics_value_invalid");
        let value = match &row[self.slot] {
            ScalarValue::Null => None,
            ScalarValue::Text(value) => Some(value.parse().map_err(|_| invalid_value())?),
            ScalarValue::Number(value) => Some(value.to_string().parse().map_err(|_| invalid_value())?),
            ScalarValue::Integer(value) => Some(value.to_string().parse().map_err(|_| invalid_value())?),
            _ => return Err(invalid_value()),
        };
        if self.observations.len() == self.window {
            self.observations.pop_front();
        }
        self.observations.push_back(value);
        let count = self.observations.iter().flatten().count();
        row.push(ScalarValue::Integer(count as i64));
        if count < self.minimum_periods {
            row.extend([ScalarValue::Null, ScalarValue::Null, ScalarValue::Null]);
            return Ok(());
        }
        let denominator = Decimal::from(count);
        let sum = self.observations.iter().flatten().fold(Decimal::from(0), |sum, value| {
            sum.add(value, PRECISION)
        });
        let mean = sum.divide(&denominator, PRECISION);
        let sum_squared = self.observations.iter().flatten().fold(Decimal::from(0), |sum, value| {
            let delta = value.subtract(&mean, PRECISION);
            sum.add(&delta.multiply(&delta, PRECISION), PRECISION)
        });
        let deviation = sum_squared.divide(&denominator, PRECISION).sqrt(PRECISION);
        let zscore = self.observations.back().and_then(Option::as_ref)
            .filter(|_| !deviation.is_zero())
            .map(|value| ScalarValue::Text(value.subtract(&mean, PRECISION).divide(&deviation, PRECISION).text()))
            .unwrap_or(ScalarValue::Null);
        row.extend([ScalarValue::Text(mean.text()), ScalarValue::Text(deviation.text()), zscore]);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn matches_python_decimal_statistics_through_nulls_and_window_expiration() {
        let mut names = vec!["input".to_owned()];
        let mut operator = RollingStatistics::compile(&json!({
            "version":"feature_rolling_statistics.v1","valueField":"input","window":3,"minimumPeriods":2
        }), &mut names).unwrap();
        let examples = [
            (ScalarValue::Text("0.1".to_owned()), json!([1,null,null,null])),
            (ScalarValue::Number(0.2), json!([2,"0.15","0.05","1"])),
            (ScalarValue::Text("0.4".to_owned()), json!([3,"0.2333333333333333333333333333333333",
                "0.1247219128924647128527916244105517", "1.336306209562121923422767404398767"])),
            (ScalarValue::Null, json!([2,"0.3","0.1",null])),
            (ScalarValue::Text("0.4".to_owned()), json!([2,"0.4","0",null])),
        ];
        for (value, expected) in examples {
            let mut row = vec![value];
            operator.step(&mut row).unwrap();
            assert_eq!(serde_json::to_value(&row[1..]).unwrap(), expected);
        }
    }
}
