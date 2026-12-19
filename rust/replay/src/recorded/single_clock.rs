//! Local evidence for single-clock historical workflow decisions.

mod asof;
mod cash_session;
mod cash_features;
pub(super) mod counterfactual;
mod decimal;
pub(in crate::recorded) mod daily_clock;
mod decision;
pub(super) mod entry_budget;
mod entry_risk;
mod feature_decimal;
mod feedback;
pub(super) mod lifecycle;
mod opening_range;
mod machine;
pub(super) mod market_close;
mod market_regime;
mod multi_asset;
mod named_features;
mod next_open;
pub(super) mod report;
mod research_session;
mod routing;
mod row_merge;
mod rolling_statistics;
#[cfg(feature = "studio-script")]
mod script_vm;
#[cfg(feature = "studio-script")]
pub(crate) use script_vm::prepare_cache as prepare_script_cache;
pub(super) mod session;
mod sizing;
pub(super) mod source_pine;
mod source_observed;
mod source_certified;
mod source_score;
pub(super) mod stock_fee;
pub(super) mod crypto;
mod technical;
mod trend_guard;
mod trend_tracker;
mod volatility_gate;
mod volume_profile;
mod windowed_computations;

use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    fs::{self, File},
    io::{BufWriter, Write},
    path::Path, sync::Arc,
    time::Instant,
};

use chrono::{DateTime, SecondsFormat, Timelike};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{
    Result, formula::{Scalar, ScalarFormula}, indicators::{Atr, Ema, Macd, Rsi}, invalid, json_line,
    plan::Task, workflow::WorkflowGraph,
};

use super::{Bar, CLOSED, CLOSED_PLAIN, CLOSED_SNAKE_CASE, Manifest, ReportInput, Side, read, studio};
use decision::DecisionRules;
use super::ml_projection::candidate::ReplayInput;
use machine::Machines;

const RAW_FIELDS: [&str; 11] = [
    "symbol", "timeframe", "timestamp", "time", "barIndex", "open", "high", "low", "close", "volume", "is_closed",
];

#[derive(Clone, Deserialize, Serialize)]
#[serde(untagged)]
enum ScalarValue {
    Null,
    Bool(bool),
    #[serde(skip_deserializing)]
    Integer(i64),
    Number(f64),
    Text(String),
    TextList(Vec<String>),
    TextMap(BTreeMap<String, String>),
    #[serde(skip_deserializing)]
    Json(Value),
}

impl ScalarValue {
    fn as_scalar(&self) -> Scalar<'_> {
        match self {
            Self::Null => Scalar::Null,
            Self::Bool(value) => Scalar::Bool(*value),
            Self::Integer(value) => Scalar::Number(*value as f64),
            Self::Number(value) => Scalar::Number(*value),
            Self::Text(value) => Scalar::Text(value),
            Self::TextList(values) => Scalar::TextList(values),
            Self::TextMap(values) => Scalar::TextMap(values),
            Self::Json(_) => Scalar::Null,
        }
    }
}

impl From<Scalar<'_>> for ScalarValue {
    fn from(value: Scalar<'_>) -> Self {
        match value {
            Scalar::Null => Self::Null,
            Scalar::Bool(value) => Self::Bool(value),
            Scalar::Number(value) => Self::Number(value),
            Scalar::Text(value) => Self::Text(value.to_owned()),
            Scalar::TextList(values) => Self::TextList(values.to_vec()),
            Scalar::TextMap(values) => Self::TextMap(values.clone()),
        }
    }
}

fn field_slot(names: &[&str], field: &str) -> Result<usize> {
    names.iter().position(|name| *name == field)
        .ok_or_else(|| invalid(format!("unknown single-clock workflow field {field}")))
}

fn numeric(value: &ScalarValue) -> Option<f64> {
    match value.as_scalar() {
        Scalar::Number(number) => Some(number),
        _ => None,
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct IndicatorPack {
    version: String,
    #[serde(default)]
    features: Vec<Indicator>,
    #[serde(default)]
    derived_features: BTreeMap<String, String>,
    hma_len: Option<u32>,
    rsi_len: Option<u32>,
    adx_len: Option<u32>,
    adx_smooth: Option<u32>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Indicator {
    #[serde(rename = "type")]
    kind: String,
    #[serde(default)]
    id: Option<String>,
    outputs: Vec<String>,
    #[serde(default)]
    inputs: BTreeMap<String, String>,
    #[serde(default)]
    params: BTreeMap<String, Value>,
}

enum IndicatorKernel {
    Atr(Atr),
    Ema(Ema),
    Rsi(Rsi),
    Sma(technical::FullWindow),
    Macd(Macd),
    Wma(technical::WeightedMean),
    Hma(technical::HullMean),
    Bollinger { window: technical::FullWindow, multiplier: f64 },
    Keltner { center: Ema, spread: Atr, multiplier: f64 },
    RelativeVolume(technical::FullWindow),
    Dmi(technical::DirectionalMovement),
    SessionVwap(technical::SessionVwap),
}

impl IndicatorKernel {
    fn session_vwap(source: &str, params: &BTreeMap<String, Value>) -> Result<Self> {
        if params.len() != 2 {
            return Err(invalid("invalid historical session VWAP parameters"));
        }
        let timezone = params.get("sessionTimezone").and_then(Value::as_str)
            .ok_or_else(|| invalid("historical session VWAP requires sessionTimezone"))?;
        let reset = params.get("resetTime").and_then(Value::as_str)
            .ok_or_else(|| invalid("historical session VWAP requires resetTime"))?;
        Ok(Self::SessionVwap(technical::SessionVwap::new(source, timezone, reset)?))
    }

    fn compile(indicator: &Indicator, width: i64) -> Result<Self> {
        let params = &indicator.params;
        let length = |key: &str, default| -> Result<u32> {
            params.get(key).map_or(Some(default), |value| value.as_u64().and_then(|value| u32::try_from(value).ok()))
                .filter(|value| *value > 0)
                .ok_or_else(|| invalid(format!("invalid single-clock indicator {key}")))
        };
        let multiplier = |key: &str| {
            params.get(key).map_or(Some(2.0), Value::as_f64).filter(|value| value.is_finite() && *value > 0.0)
                .ok_or_else(|| invalid(format!("invalid single-clock indicator {key}")))
        };
        let allowed = |fields: &[&str]| params.keys().all(|key| fields.contains(&key.as_str()));
        match indicator.kind.as_str() {
            "macd" if allowed(&["fastLength", "slowLength", "signalLength"]) =>
                Ok(Self::Macd(Macd::new(length("fastLength",12)?, length("slowLength",26)?, length("signalLength",9)?))),
            "bollinger_bands" if allowed(&["length","stdDevMultiplier"]) =>
                Ok(Self::Bollinger { window:technical::FullWindow::new(length("length",20)?), multiplier:multiplier("stdDevMultiplier")? }),
            "keltner_channels" if allowed(&["length","atrLength","atrMultiplier"]) =>
                Ok(Self::Keltner { center:Ema::new(length("length",20)?), spread:Atr::new(length("atrLength",10)?,width),
                    multiplier:multiplier("atrMultiplier")? }),
            "relative_volume" if allowed(&["lookback"]) =>
                Ok(Self::RelativeVolume(technical::FullWindow::new(length("lookback",20)?))),
            "dmi" if allowed(&["length","smoothing"]) =>
                Ok(Self::Dmi(technical::DirectionalMovement::new(length("length",14)?, length("smoothing",14)?))),
            "adx" if allowed(&["length"]) => {
                let length = length("length", 14)?;
                Ok(Self::Dmi(technical::DirectionalMovement::new(length, length)))
            }
            "atr" if allowed(&["length"]) => Ok(Self::Atr(Atr::new(length("length",14)?, width))),
            "ema" if allowed(&["length"]) => Ok(Self::Ema(Ema::new(length("length",20)?))),
            "rsi" if allowed(&["length"]) => Ok(Self::Rsi(Rsi::new(length("length",14)?))),
            "sma" if allowed(&["length"]) => Ok(Self::Sma(technical::FullWindow::new(length("length",20)?))),
            "wma" if allowed(&["length"]) => Ok(Self::Wma(technical::WeightedMean::new(length("length",20)?))),
            "hma" if allowed(&["length"]) => Ok(Self::Hma(technical::HullMean::new(length("length",30)?))),
            _ => Err(invalid(format!("unsupported single-clock indicator {}", indicator.kind))),
        }
    }

    fn ports(kind: &str) -> &'static [&'static str] {
        match kind {
            "macd" => &["line","signal","histogram"],
            "bollinger_bands" => &["middle","upper","lower","bandwidth"],
            "keltner_channels" => &["middle","upper","lower"],
            "relative_volume" => &["ratio","averageVolume"],
            "dmi" => &["plusDi","minusDi","adx"],
            _ => &["value"],
        }
    }

    fn values(&mut self, bar: Bar, input: Option<f64>) -> [Option<f64>; 4] {
        let value = match self {
            Self::Atr(atr) => atr.update(bar.start, bar.high, bar.low, bar.close),
            Self::Ema(ema) => input.map(|value| ema.update(value)),
            Self::Rsi(rsi) => rsi.update_optional(input),
            Self::Wma(wma) => wma.update(input),
            Self::Hma(hma) => hma.update(input),
            Self::Sma(window) => { window.push(input); window.mean() }
            Self::Macd(macd) => {
                let Some(value) = input else { return [None; 4] };
                let (line, signal) = macd.update(value);
                return [Some(line), Some(signal), Some(line - signal), None];
            }
            Self::Bollinger { window, multiplier } => {
                window.push(input);
                let Some(mean) = window.mean() else { return [None; 4] };
                let spread = *multiplier * window.stddev(mean);
                let (upper, lower) = (mean + spread, mean - spread);
                return [Some(mean), Some(upper), Some(lower), (mean != 0.0).then(|| (upper-lower)/mean.abs())];
            }
            Self::Keltner { center, spread, multiplier } => {
                let middle = input.map(|value| center.update(value));
                let spread = spread.update(bar.start,bar.high,bar.low,bar.close).map(|value| *multiplier * value);
                let range = middle.zip(spread);
                return [middle, range.map(|(middle, spread)| middle + spread), range.map(|(middle, spread)| middle - spread), None];
            }
            Self::RelativeVolume(window) => {
                window.push(input);
                let average = window.mean();
                return [input.zip(average.filter(|average| *average != 0.0)).map(|(value, average)| value / average),average,None,None];
            }
            Self::Dmi(movement) => return movement.update(bar),
            Self::SessionVwap(vwap) => vwap.update(bar),
        };
        [value, None, None, None]
    }
}

struct Features {
    names: Vec<String>,
    indicators: Vec<(IndicatorKernel, Option<usize>, usize)>,
    formulas: Vec<(usize, ScalarFormula)>,
    formula_slots: Vec<usize>,
    computations: Vec<Computation>,
    capacity: usize,
    history: VecDeque<Vec<ScalarValue>>,
    node_id: Option<String>,
    computation_identities: Vec<ComputationIdentity>,
    computed_rows: usize,
}

struct ComputationIdentity {
    id: String,
    implementation: String,
    version: &'static str,
    mode: &'static str,
}

impl ComputationIdentity {
    fn new(id: String, implementation: String, formula: bool) -> Self {
        let (version, mode) = if formula {
            ("2.0.0", "FORMULA_EVALUATION")
        } else {
            ("1.0.0", "NATIVE_STREAMING")
        };
        Self { id, implementation, version, mode }
    }
}

enum FeatureComputation {
    Cash(cash_features::Kernel),
    Indicator { kernel: IndicatorKernel, source: Option<usize>, outputs: Vec<usize> },
    Formula { inputs: Vec<usize>, program: ScalarFormula },
    PineAtr(technical::PineAtr),
    Obv { kernel: technical::Obv, close: usize, volume: usize },
    Rolling { kernel: technical::RollingStatistic, input: usize },
    InRangeRatio { kernel: windowed_computations::InRangeRatio, inputs: [usize; 3] },
    SessionQuantile { kernel: windowed_computations::SessionQuantile, source: usize },
}

struct Computation {
    kernel: FeatureComputation,
    condition: Option<ComputationCondition>,
}

struct ComputationCondition {
    program: ScalarFormula,
    inputs: Vec<usize>,
    fail_on_null: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct V3Pack {
    version: String,
    computations: Vec<V3Computation>,
    #[serde(default, rename = "preserveSourceAvailability")]
    _preserve_source_availability: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct V3Computation {
    id: String,
    kind: String,
    implementation: Value,
    inputs: BTreeMap<String, Value>,
    parameters: Value,
    outputs: BTreeMap<String, String>,
    condition: Value,
}

fn order_computations(mut pending: Vec<V3Computation>, source: &[String]) -> Result<Vec<V3Computation>> {
    let mut ready = source.iter().cloned().collect::<BTreeSet<_>>();
    let mut ordered = Vec::with_capacity(pending.len());
    while !pending.is_empty() {
        let index = pending.iter().position(|computation| {
            computation.inputs.values().all(|reference| reference["ref"].as_str()
                .and_then(|reference| reference.strip_prefix("feature.")).is_none_or(|name| ready.contains(name)))
        }).ok_or_else(|| invalid("historical computations contain an unresolved or cyclic feature input"))?;
        let computation = pending.remove(index);
        ready.extend(computation.outputs.values().cloned());
        ordered.push(computation);
    }
    Ok(ordered)
}

impl Features {
    fn compile(config: &Value, width: i64) -> Result<Self> {
        if config["version"] == "indicator_pack.v3" {
            return Self::compile_v3(config, width);
        }
        let pack: IndicatorPack = serde_json::from_value(config.clone())?;
        if pack.version != "indicator_pack.v2" {
            return Err(invalid("unsupported single-clock indicator pack version"));
        }
        let mut names: Vec<_> = RAW_FIELDS.into_iter().map(str::to_owned).collect();
        let mut indicators = Vec::with_capacity(pack.features.len());
        let mut computation_identities = Vec::new();
        let mut configured = pack.features.into_iter().enumerate().map(|(index, mut indicator)| {
            if indicator.id.as_ref().is_none_or(String::is_empty) {
                indicator.id = Some(format!("{}_{}", indicator.kind, index + 1));
            }
            indicator
        }).collect::<Vec<_>>();
        if ["hmaLen", "rsiLen", "adxLen", "adxSmooth"].iter().any(|field| config.get(*field).is_some())
            || configured.is_empty() && config.get("derivedFeatures").is_none()
        {
            let aliases: BTreeSet<_> = configured.iter().flat_map(|indicator| indicator.outputs.iter().map(String::as_str)).collect();
            let length = |value: Option<u32>, default| json!(value.filter(|length| *length != 0).unwrap_or(default));
            let legacy = [
                ("hma", vec!["hma"], BTreeMap::from([("length".into(), length(pack.hma_len, 30))])),
                ("rsi", vec!["rsi"], BTreeMap::from([("length".into(), length(pack.rsi_len, 14))])),
                ("atr", vec!["atr"], BTreeMap::from([("length".into(), json!(14))])),
                ("dmi", vec!["plusDi", "minusDi", "adx"], BTreeMap::from([
                    ("length".into(), length(pack.adx_len, 14)), ("smoothing".into(), length(pack.adx_smooth, 14)),
                ])),
            ];
            let mut features = legacy.into_iter().filter(|(_, outputs, _)| outputs.iter().all(|alias| !aliases.contains(alias)))
                .map(|(kind, outputs, params)| Indicator {kind:kind.into(), id:Some(format!("__legacy_{kind}")),
                    outputs:outputs.into_iter().map(str::to_owned).collect(), inputs:BTreeMap::new(), params}).collect::<Vec<_>>();
            features.append(&mut configured);
            configured = features;
        }
        for indicator in configured {
            let ports = IndicatorKernel::ports(&indicator.kind);
            if indicator.outputs.is_empty() || indicator.outputs.len() > ports.len() {
                return Err(invalid("unsupported v2 indicator output mapping"));
            }
            let source = if indicator.kind == "relative_volume" { "volume" }
                else { indicator.inputs.get("source").map(String::as_str).unwrap_or("close") };
            let source = source.strip_prefix("bar.").or_else(|| source.strip_prefix("feature.")).unwrap_or(source);
            let (kernel, source) = if indicator.kind == "session_vwap" {
                if indicator.inputs.keys().any(|key| key != "source") {
                    return Err(invalid("invalid historical session VWAP parameters"));
                }
                (IndicatorKernel::session_vwap(source, &indicator.params)?, None)
            } else {
                let slot = field_slot(&names.iter().map(String::as_str).collect::<Vec<_>>(), source)?;
                (IndicatorKernel::compile(&indicator, width)?, Some(slot))
            };
            indicators.push((kernel, source, indicator.outputs.len()));
            let id = indicator.id.expect("assigned v2 computation identity");
            computation_identities.push(ComputationIdentity::new(id, indicator.kind, false));
            names.extend(indicator.outputs);
        }
        let first_formula = names.len();
        names.extend(pack.derived_features.keys().cloned());
        if names.iter().collect::<std::collections::BTreeSet<_>>().len() != names.len() {
            return Err(invalid("single-clock indicator pack has duplicate output fields"));
        }
        let aliases: Vec<_> = RAW_FIELDS.iter().map(|name| format!("bar.{name}")).collect();
        let formula_names: Vec<_> = names.iter().chain(&aliases).map(String::as_str).collect();
        let formula_slots: Vec<_> = (0..names.len()).chain(0..RAW_FIELDS.len()).collect();
        let mut pending = pack.derived_features.values().enumerate().map(|(index, source)| {
            let formula = ScalarFormula::compile(source, &formula_names)?;
            let dependencies: Vec<_> = formula.input_dependencies().into_iter().map(|slot| formula_slots[slot]).collect();
            Ok((first_formula + index, formula, dependencies))
        }).collect::<Result<Vec<_>>>()?;
        let mut evaluated = vec![true; names.len()];
        evaluated[first_formula..].fill(false);
        let mut formulas = Vec::with_capacity(pending.len());
        let mut capacity = 1;
        while !pending.is_empty() {
            let index = pending.iter().position(|(_, _, deps)| deps.iter().all(|&slot| evaluated[slot]))
                .ok_or_else(|| invalid("single-clock derived features contain a cycle"))?;
            let (slot, formula, _) = pending.remove(index);
            evaluated[slot] = true;
            capacity = capacity.max(formula.lookback() + 1);
            computation_identities.push(ComputationIdentity::new(
                format!("formula_{}", names[slot]), "feature_formula".into(), true,
            ));
            formulas.push((slot, formula));
        }
        Ok(Self { names, indicators, formulas, formula_slots, computations: Vec::new(), capacity, history: VecDeque::new(),
            node_id: None, computation_identities, computed_rows: 0 })
    }

    fn compile_v3(config: &Value, width: i64) -> Result<Self> {
        Self::compile_computations(config, width, RAW_FIELDS.into_iter().map(str::to_owned).collect(), false)
    }

    fn compile_computations(config: &Value, width: i64, mut names: Vec<String>, transform: bool) -> Result<Self> {
        let V3Pack { version, computations, .. } = serde_json::from_value(config.clone())?;
        let expected = if transform { "computation_transform.v1" } else { "indicator_pack.v3" };
        if version != expected { return Err(invalid("unsupported historical computation stage version")); }
        let mut compiled = Vec::with_capacity(computations.len());
        let mut computation_identities = Vec::with_capacity(computations.len());
        let mut ids = std::collections::BTreeSet::new();
        let mut capacity = 1;
        for computation in order_computations(computations, &names)? {
            if computation.id.is_empty() || !ids.insert(computation.id.clone()) {
                return Err(invalid("invalid v3 historical computation identity"));
            }
            let fields: Vec<_> = names.iter().map(String::as_str).collect();
            let slot = |operand: &Value| -> Result<usize> {
                let reference = operand["ref"].as_str()
                    .ok_or_else(|| invalid("historical v3 computation requires a series reference"))?;
                if operand["type"] != "series" {
                    return Err(invalid("unsupported historical computation input type"));
                }
                let source = if transform { "source." } else { "bar." };
                let field = reference.strip_prefix(source).or_else(|| reference.strip_prefix("feature."))
                    .ok_or_else(|| invalid("unsupported historical computation reference"))?;
                field_slot(&fields, field)
            };
            let implementation = computation.implementation["name"].as_str()
                .ok_or_else(|| invalid("missing historical v3 implementation name"))?;
            let indicator = computation.kind == "indicator" && computation.implementation["version"] == "1.0.0";
            let one_output = || -> Result<Vec<String>> {
                let value = computation.outputs.get("value").filter(|_| computation.outputs.len() == 1)
                    .ok_or_else(|| invalid("historical computation requires one value output"))?;
                Ok(vec![value.clone()])
            };
            let input = |name: &str| computation.inputs.get(name).ok_or_else(|| invalid(format!("missing historical computation input {name}")));
            let raw_inputs = |fields: &[&str]| fields.iter().all(|&name| computation.inputs.get(name).is_some_and(|value|
                value["type"] == "series" && value["ref"] == format!("{}.{name}", if transform {"source"} else {"bar"})
            ));
            let formula_bindings = || -> Result<(Vec<String>, Vec<usize>)> {
                let mut symbols = names.clone();
                let mut slots = (0..names.len()).collect::<Vec<_>>();
                for (key, reference) in &computation.inputs {
                    symbols.push(format!("input.{key}"));
                    slots.push(slot(reference)?);
                }
                for field in RAW_FIELDS {
                    if let Some(index) = names.iter().position(|name| name == field) {
                        symbols.push(format!("bar.{field}"));
                        slots.push(index);
                    }
                }
                Ok((symbols, slots))
            };
            let condition = match computation.condition["type"].as_str() {
                None if computation.condition.is_null() => None,
                Some("always") if computation.condition.as_object().is_some_and(|condition| condition.len() == 1) => None,
                Some("expression") => {
                    let null = computation.condition["onNull"].as_str().unwrap_or("false");
                    if !matches!(null, "false" | "fail")
                        || computation.condition["onFalse"].as_str().unwrap_or("null") != "null"
                        || computation.condition["language"].as_str().unwrap_or("feature_formula.v2") != "feature_formula.v2"
                    {
                        return Err(invalid("unsupported historical computation condition policy"));
                    }
                    let expression = computation.condition["expression"].as_str()
                        .ok_or_else(|| invalid("missing historical computation condition expression"))?;
                    let (symbols, inputs) = formula_bindings()?;
                    let symbols = symbols.iter().map(String::as_str).collect::<Vec<_>>();
                    let program = ScalarFormula::compile(expression, &symbols)?;
                    capacity = capacity.max(program.lookback() + 1);
                    Some(ComputationCondition { program, inputs, fail_on_null: null == "fail" })
                }
                _ => return Err(invalid("unsupported historical computation condition")),
            };
            let (step, outputs) = if computation.kind == "formula"
                && implementation == "feature_formula" && computation.implementation["version"] == "2.0.0"
                && computation.parameters["language"] == "feature_formula.v2"
            {
                let (symbols, inputs) = formula_bindings()?;
                let arguments: Vec<_> = symbols.iter().map(String::as_str).collect();
                let expression = computation.parameters["expression"].as_str()
                    .ok_or_else(|| invalid("historical v3 formula has no expression"))?;
                let program = ScalarFormula::compile(expression, &arguments)?;
                capacity = capacity.max(program.lookback() + 1);
                let output = computation.outputs.get("value").ok_or_else(|| invalid("historical v3 formula requires one output"))?;
                if computation.outputs.len() != 1 {
                    return Err(invalid("historical v3 formula requires one output"));
                }
                (FeatureComputation::Formula { inputs, program }, vec![output.clone()])
            } else if !transform && indicator && implementation == "session_vwap" {
                // The shared kernel consumes the observed bar directly, including volume and clock.
                let source = input("source")?;
                if computation.inputs.len() != 2 || source["type"] != "series" || !raw_inputs(&["volume"]) {
                    return Err(invalid("historical session VWAP requires a price series and bar.volume"));
                }
                let price = source["ref"].as_str().and_then(|name| name.strip_prefix("bar."))
                    .ok_or_else(|| invalid("historical session VWAP requires the original market bar"))?;
                let kernel = IndicatorKernel::session_vwap(price, &serde_json::from_value(computation.parameters)?)?;
                (FeatureComputation::Indicator { kernel, source: None, outputs: vec![0] }, one_output()?)
            } else if indicator && implementation == "pine_atr" {
                if computation.inputs.len() != 4 || !raw_inputs(&["high", "low", "close", "timestamp"]) {
                    return Err(invalid("historical Pine ATR requires the original closed source row"));
                }
                let length = computation.parameters["length"].as_u64()
                    .or_else(|| computation.parameters["length"].is_null().then_some(14))
                    .and_then(|value| u32::try_from(value).ok()).filter(|length| *length > 0)
                    .ok_or_else(|| invalid("invalid historical Pine ATR length"))?;
                (FeatureComputation::PineAtr(technical::PineAtr::new(length)), one_output()?)
            } else if indicator && implementation == "obv" {
                if computation.inputs.len() != 3 || !raw_inputs(&["timestamp"])
                    || computation.parameters.as_object().is_none_or(|params| !params.is_empty())
                {
                    return Err(invalid("historical OBV requires the original closed source clock"));
                }
                (FeatureComputation::Obv { kernel: technical::Obv::default(),
                    close: slot(input("source")?)?, volume: slot(input("volume")?)? }, one_output()?)
            } else if indicator && implementation == "rolling_in_range_ratio" {
                if computation.inputs.len() != 3 || computation.outputs.len() != 3 {
                    return Err(invalid("historical in-range ratio requires three inputs and outputs"));
                }
                let outputs = ["ratio", "matchCount", "sampleCount"].into_iter().map(|port| {
                    computation.outputs.get(port).cloned().ok_or_else(|| invalid("missing historical in-range ratio output"))
                }).collect::<Result<Vec<_>>>()?;
                let inputs = [slot(input("source")?)?, slot(input("lowerBound")?)?, slot(input("upperBound")?)?];
                let kernel = windowed_computations::InRangeRatio::new(serde_json::from_value(computation.parameters)?)?;
                (FeatureComputation::InRangeRatio { kernel, inputs }, outputs)
            } else if indicator && implementation == "session_time_quantile" {
                if computation.inputs.len() != 2 || !raw_inputs(&["timestamp"]) {
                    return Err(invalid("historical session quantile requires the original market timestamp"));
                }
                let source = slot(input("source")?)?;
                let kernel = windowed_computations::SessionQuantile::new(serde_json::from_value(computation.parameters)?)?;
                (FeatureComputation::SessionQuantile { kernel, source }, one_output()?)
            } else if indicator && let Some(kernel) = technical::RollingStatistic::compile(implementation, &computation.parameters)? {
                if computation.inputs.len() != 1 {
                    return Err(invalid("rolling statistic requires one source"));
                }
                (FeatureComputation::Rolling { kernel, input: slot(input("source")?)? }, one_output()?)
            } else if !transform && indicator
                && matches!(implementation, "us_cash_session_ohlc" | "us_cash_prior_session_poc") {
                let (ports, outputs): (&[&str], &[&str]) = if implementation=="us_cash_session_ohlc" {
                    (&["open","high","low","close"], &["open","high","low","close","ibs"])
                } else { (&["open","high","low","close","volume"],&["poc"]) };
                if computation.inputs.len()!=ports.len() || ports.iter().any(|&port| {
                    computation.inputs.get(port).is_none_or(|input|input["type"]!="series" || input["ref"]!=format!("bar.{port}"))
                }) || computation.outputs.len()!=outputs.len() {
                    return Err(invalid("US cash feature inputs must use the original 1m market bar"));
                }
                let outputs = outputs.iter().map(|output|computation.outputs.get(*output).cloned()
                    .ok_or_else(||invalid("missing US cash feature output"))).collect::<Result<Vec<_>>>()?;
                let kernel=cash_features::Kernel::compile(implementation,width,&computation.parameters)?;
                (FeatureComputation::Cash(kernel),outputs)
            } else if indicator {
                let (mut selectors, outputs): (Vec<_>, Vec<_>) = IndicatorKernel::ports(implementation).iter().enumerate()
                    .filter_map(|(index, &name)| computation.outputs.get(name).map(|output| (index, output.clone()))).unzip();
                if outputs.is_empty() || computation.outputs.len() != outputs.len() {
                    return Err(invalid("historical indicator output mapping is invalid"));
                }
                if implementation == "adx" { selectors[0] = 2; }
                let source = if matches!(implementation,"atr" | "dmi" | "adx") {
                    if !matches!(computation.inputs.len(),3|4) || !raw_inputs(&["high","low","close"])
                        || computation.inputs.len() == 4 && !raw_inputs(&["timestamp"]) {
                        return Err(invalid("historical range indicator requires observed high, low and close"));
                    }
                    field_slot(&fields, "close")?
                } else if implementation == "keltner_channels" {
                    if computation.inputs.len() != 5 || !raw_inputs(&["high","low","close","timestamp"]) {
                        return Err(invalid("historical Keltner channels require the observed market bar"));
                    }
                    slot(input("source")?)?
                } else if implementation == "relative_volume" {
                    if computation.inputs.len() != 1 {
                        return Err(invalid("historical relative volume requires one volume source"));
                    }
                    slot(input("volume")?)?
                } else {
                    if computation.inputs.len() != 1 {
                        return Err(invalid("historical v3 indicator requires one source"));
                    }
                    slot(computation.inputs.get("source").ok_or_else(|| invalid("historical indicator source is missing"))?)?
                };
                let spec = Indicator {
                    kind: implementation.into(), id: None, inputs: BTreeMap::new(), outputs: outputs.clone(),
                    params: serde_json::from_value(computation.parameters)?,
                };
                let kernel = IndicatorKernel::compile(&spec, width)?;
                (FeatureComputation::Indicator { kernel, source: Some(source), outputs: selectors }, outputs)
            } else {
                return Err(invalid("unsupported historical v3 computation implementation"));
            };
            for output in outputs {
                if output.is_empty() || names.contains(&output) {
                    return Err(invalid("duplicate historical v3 computation field"));
                }
                names.push(output);
            }
            computation_identities.push(ComputationIdentity::new(
                computation.id, implementation.into(), computation.kind == "formula",
            ));
            compiled.push(Computation { kernel: step, condition });
        }
        Ok(Self { names, indicators: Vec::new(), formulas: Vec::new(), formula_slots: Vec::new(),
            computations: compiled, capacity, history: VecDeque::new(), node_id: None, computation_identities,
            computed_rows: 0 })
    }

    fn for_node(mut self, id: &str) -> Self {
        self.node_id = Some(id.to_owned());
        self
    }

    fn directional_kernels(&mut self) -> impl Iterator<Item = &mut technical::DirectionalMovement> {
        self.indicators.iter_mut().filter_map(|(kernel, _, _)| match kernel {
            IndicatorKernel::Dmi(movement) => Some(movement),
            _ => None,
        }).chain(self.computations.iter_mut().filter_map(|computation| match &mut computation.kernel {
            FeatureComputation::Indicator {kernel:IndicatorKernel::Dmi(movement), ..} => Some(movement),
            _ => None,
        }))
    }

    fn initialize_indicators(&mut self, bars: &[Bar]) {
        for movement in self.directional_kernels() {
            movement.initialize(bars);
        }
    }

    fn emit_computations(&self, capture: &mut report::Capture<'_>) -> Result<()> {
        let Some(node) = &self.node_id else { return Ok(()) };
        if self.computed_rows > 0 {
            for computation in &self.computation_identities {
                capture.computation(json!({
                    "nodeId":node,"computationId":computation.id,"implementation":computation.implementation,
                    "implementationVersion":computation.version,"mode":computation.mode,
                    "rowCount":self.computed_rows,"numericOperations":"NOT_COUNTED",
                }))?;
            }
        }
        Ok(())
    }

    fn step(&mut self, bar: Bar, clock: &Clock<'_>, index: usize) -> Result<Vec<ScalarValue>> {
        let mut row = vec![
            ScalarValue::Text(clock.symbol.into()),
            ScalarValue::Text(clock.timeframe.into()),
            ScalarValue::Text(clock.timestamp.clone()),
            ScalarValue::Text(clock.local_time.clone()),
            ScalarValue::Integer(index as i64),
            ScalarValue::Number(bar.open),
            ScalarValue::Number(bar.high),
            ScalarValue::Number(bar.low),
            ScalarValue::Number(bar.close),
            ScalarValue::Number(bar.volume),
            // Historical admission rejects open or conflicting rows. The feature
            // frame exposes closed intervals even for the bare OHLCV schema.
            ScalarValue::Bool(true),
        ];
        for (kernel, source, outputs) in &mut self.indicators {
            let values = kernel.values(bar, source.and_then(|slot| numeric(&row[slot])));
            row.extend(values.into_iter().take(*outputs).map(|value| value.map_or(ScalarValue::Null, ScalarValue::Number)));
        }
        self.compute(bar, row)
    }

    fn bind_cash(&mut self, calendar: Option<&cash_features::Calendar>) -> Result<()> {
        for computation in &mut self.computations {
            if let FeatureComputation::Cash(kernel)=&mut computation.kernel {
                kernel.bind(calendar)?;
            }
        }
        Ok(())
    }

    fn compute(&mut self, bar: Bar, mut row: Vec<ScalarValue>) -> Result<Vec<ScalarValue>> {
        self.computed_rows += 1;
        let evaluate = |program: &ScalarFormula, inputs: &[usize], row: &[ScalarValue]| -> Result<ScalarValue> {
            let value = program.evaluate_with_history(|slot, age| {
                let slot = inputs[slot];
                if age == 0 { row[slot].as_scalar() }
                else { self.history.get(age - 1).map_or(Scalar::Null, |past| past[slot].as_scalar()) }
            })?;
            Ok(value.into())
        };
        for computation in &mut self.computations {
            let output_start = row.len();
            match &mut computation.kernel {
                FeatureComputation::Cash(kernel) => kernel.append(bar,&mut row)?,
                FeatureComputation::Indicator { kernel, source, outputs } => {
                    let values = kernel.values(bar, source.and_then(|slot| numeric(&row[slot])));
                    row.extend(outputs.iter().map(|&port| values[port].map_or(ScalarValue::Null, ScalarValue::Number)));
                }
                FeatureComputation::Formula { inputs, program } => {
                    row.push(evaluate(program, inputs, &row)?);
                }
                FeatureComputation::PineAtr(kernel) => {
                    row.push(kernel.update(bar).map_or(ScalarValue::Null, ScalarValue::Number));
                }
                FeatureComputation::Obv { kernel, close, volume } => {
                    let (Scalar::Number(close), Scalar::Number(volume)) = (row[*close].as_scalar(), row[*volume].as_scalar()) else {
                        return Err(invalid("obv requires numeric prices and volume"));
                    };
                    row.push(ScalarValue::Number(kernel.update(close, volume)?));
                }
                FeatureComputation::Rolling { kernel, input } => {
                    let value = match row[*input].as_scalar() { Scalar::Number(value) => Some(value), _ => None };
                    row.push(kernel.update(value).map_or(ScalarValue::Null, ScalarValue::Number));
                }
                FeatureComputation::InRangeRatio { kernel, inputs } => {
                    let (matches, samples) = kernel.update(inputs.map(|slot| numeric(&row[slot])));
                    row.extend([
                        matches.map_or(ScalarValue::Null, |count| ScalarValue::Number(count as f64 / samples as f64)),
                        matches.map_or(ScalarValue::Null, |count| ScalarValue::Integer(count as i64)),
                        ScalarValue::Integer(samples as i64),
                    ]);
                }
                FeatureComputation::SessionQuantile { kernel, source } => {
                    row.push(kernel.update(bar.start, numeric(&row[*source]))?.map_or(ScalarValue::Null, ScalarValue::Number));
                }
            }
            if let Some(condition) = &computation.condition {
                let value = evaluate(&condition.program, &condition.inputs, &row)?;
                if matches!(value, ScalarValue::Null) && condition.fail_on_null {
                    return Err(invalid("historical computation condition evaluated to null"));
                }
                if !value.as_scalar().truth() { row[output_start..].fill(ScalarValue::Null); }
            }
        }
        row.resize(self.names.len(), ScalarValue::Null);
        for (slot, formula) in &self.formulas {
            let value = formula.evaluate_with_history(|slot, age| {
                let slot = self.formula_slots[slot];
                if age == 0 {
                    row[slot].as_scalar()
                } else {
                    self.history.get(age - 1).map_or(Scalar::Null, |past| past[slot].as_scalar())
                }
            })?;
            row[*slot] = value.into();
        }
        self.history.push_front(row.clone());
        self.history.truncate(self.capacity - 1);
        Ok(row)
    }
}

#[derive(Clone)]
struct Clock<'a> {
    symbol: &'a str,
    timeframe: &'a str,
    timestamp: String,
    signal_timestamp: String,
    local_time: String,
}

fn clock_of_day(seconds: i64) -> String {
    format!("{:02}:{:02}:{:02}", seconds / 3600, seconds / 60 % 60, seconds % 60)
}

impl<'a> Clock<'a> {
    fn new(bar: Bar, symbol: &'a str, timeframe: &'a str) -> Result<Self> {
        let timestamp = DateTime::from_timestamp(bar.start, 0)
            .ok_or_else(|| invalid("invalid single-clock timestamp"))?;
        let local = if bar.source_flags & super::CRYPTO_UTC != 0 {
            bar.start.rem_euclid(86_400)
        } else if bar.end - bar.start >= 3600 {
            i64::from(timestamp.with_timezone(&chrono_tz::America::New_York).num_seconds_from_midnight())
        } else {
            (i64::from(bar.ny_close_second) - (bar.end - bar.start)).rem_euclid(86_400)
        };
        let local_time = clock_of_day(local);
        Ok(Self {
            symbol, timeframe, local_time,
            timestamp: timestamp.to_rfc3339_opts(SecondsFormat::Secs, true),
            signal_timestamp: timestamp.to_rfc3339_opts(SecondsFormat::Secs, false),
        })
    }
}

pub enum SignalTraceTask<'a> {
    Backtest { run_id: &'a str },
    Simulation { input_start: Option<i64> },
}

#[derive(Clone, Copy)]
enum FillModel {
    NextOpen,
    BarClose,
}

#[derive(Clone, Copy)]
struct ContractFee {
    per_unit: f64,
    multiplier: f64,
    versioned: bool,
}

impl ContractFee {
    fn side(self, quantity: f64) -> f64 {
        let raw = if self.versioned {
            let exact = || {
                let (rate, scale) = decimal::parts(self.per_unit)?;
                let units = i128::try_from(quantity as u128).ok()?;
                let numerator = rate.checked_mul(units)?;
                let precision = 100_000_000;
                if scale > precision {
                    let scaled = numerator.checked_mul(precision)?;
                    let rounded = scaled.checked_add(scale / 2)? / scale;
                    Some(rounded as f64 / precision as f64)
                } else {
                    Some(numerator as f64 / scale as f64)
                }
            };
            exact().unwrap_or(self.per_unit * quantity)
        } else {
            self.per_unit * quantity
        };
        raw * self.multiplier
    }

    fn settlement_fees(self, total: f64, slice: f64) -> (f64, f64) {
        let entry = self.side(total);
        if total == slice { (entry, entry) }
        else { (entry * slice / total, self.side(slice)) }
    }
}

#[derive(Clone, Copy)]
pub(super) struct Execution {
    initial_cash: f64,
    slippage_ticks: f64,
    quantity: f64,
    sizing: sizing::Sizing,
    round_trip_fee: f64,
    slice_fee_per_contract: Option<f64>,
    sized_contract_fee: Option<ContractFee>,
    stock_fees: Option<stock_fee::StockFees>,
    crypto_market: Option<crypto::Market>,
    point_value: f64,
    tick_size: f64,
    max_holding_bars: u64,
    fill: FillModel,
}

impl Execution {
    fn slipped(self, raw: f64, direction: f64) -> f64 {
        if self.crypto_market.is_some() || self.stock_fees.is_some() && self.slippage_ticks != 0.0 {
            let price = super::ledger::quantize(
                raw + direction * self.slippage_ticks * self.tick_size, self.tick_size, direction > 0.0,
            );
            if self.crypto_market.is_some()
                && let Some((tick_units, scale)) = decimal::parts(self.tick_size)
                && let Some(ticks) = ((price / self.tick_size).round() as i128).checked_mul(tick_units)
                && let Ok(exact) = decimal::render(ticks, scale).parse()
            {
                return exact;
            }
            price
        } else {
            raw + direction * self.slippage_ticks.ceil() * self.tick_size
        }
    }
}

impl Default for Execution {
    fn default() -> Self {
        Self {
            initial_cash: 100_000.0, slippage_ticks: 1.0, quantity: 1.0, sizing: sizing::Sizing::default(),
            point_value: crate::plan::POINT_VALUE, tick_size: crate::plan::TICK_SIZE,
            round_trip_fee: super::ledger::FEE_PER_SIDE * 2.0, slice_fee_per_contract: Some(super::ledger::FEE_PER_SIDE),
            sized_contract_fee: None, stock_fees: None, crypto_market: None, max_holding_bars: 0, fill: FillModel::NextOpen,
        }
    }
}

pub fn run(fixture: &Path, workflow: &Path, output: &Path, mode: Option<SignalTraceTask<'_>>) -> Result<()> {
    execute(fixture, workflow, output, mode, None)
}

pub fn run_studio(fixture: &Path, workflow: &Path, plan: &Path, output: &Path, report_only: bool) -> Result<()> {
    let started = Instant::now();
    let plan = report::Plan::load(plan)?;
    execute(fixture, workflow, output, Some(plan.mode()), Some((&plan, report_only, started)))
}

pub(super) struct Program<'a> {
    symbol: &'a str,
    pub(super) timeframe: &'a str,
    width: i64,
    features: Features,
    additional_features: Vec<Features>,
    named_features: Option<named_features::NamedFeatures<'a>>,
    anchor_width: usize,
    steps: Vec<FeatureStep<'a>>,
    names: Vec<String>,
    rules: Option<DecisionRules>,
    router: Option<routing::Router<'a>>,
    lifecycle: bool,
    feedback: bool,
    stateful: bool,
    volatility_gate: Option<volatility_gate::Gate>,
    tracker: Option<trend_tracker::Tracker>,
    trend_guard: Option<trend_guard::Guard<'a>>,
    matching_minutes: Option<Arc<[Bar]>>,
    #[cfg(feature = "studio-script")]
    coded_signal: Option<CodedSignal<'a>>,
}

#[cfg(feature = "studio-script")]
struct CodedSignal<'a> {
    config: &'a Value,
    projection: &'a str,
    feature_node_id: &'a str,
    feature_kind: &'a str,
    feature_config: &'a Value,
    market_config: Option<&'a Value>,
    checkpoint_hash: Option<String>,
    computation_plan: Option<Value>,
    retained_feature_rows: usize,
    snapshots: Vec<CodedSnapshot<'a>>,
}

#[cfg(feature = "studio-script")]
struct CodedSnapshot<'a> {
    port: &'a str,
    path: &'a str,
    config: &'a Value,
}

#[cfg(feature = "studio-script")]
impl CodedSnapshot<'_> {
    fn clock(value: &Value) -> String {
        let label = value.as_str().map(str::trim).filter(|label| !label.is_empty());
        let clock = if let Some(label) = label {
            DateTime::parse_from_rfc3339(label).ok().map(|clock| clock.to_utc())
                .or_else(|| label.replace(' ', "T").parse::<chrono::NaiveDateTime>().ok().map(|clock| clock.and_utc()))
                .or_else(|| label.parse::<chrono::NaiveDate>().ok()?.and_hms_opt(0, 0, 0).map(|clock| clock.and_utc()))
        } else { Some(chrono::Utc::now()) };
        clock.map_or_else(|| label.unwrap_or_default().to_owned(), |clock| {
            let format = if clock.timestamp_subsec_micros() == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros };
            clock.to_rfc3339_opts(format, false)
        })
    }

    fn project(&self, primary_symbol: &str, positions: &[Value]) -> Value {
        let snapshot = if self.port == "market" {
            let quote = &self.config["quote"];
            let symbol = if entry_risk::truthy(&quote["symbol"]) { quote["symbol"].as_str() } else { Some(primary_symbol) };
            let symbol = symbol.map(str::trim).filter(|symbol| !symbol.is_empty()).map(str::to_uppercase);
            let number = |value: &Value| value.as_str().map(|value| value.replace('%', "").trim().parse::<f64>().ok())
                .unwrap_or_else(|| value.as_f64()).filter(|number| number.is_finite() && *number != 0.0);
            let price = ["last", "price", "markPrice"].into_iter().map(|field| &quote[field])
                .find(|value| entry_risk::truthy(value)).and_then(number).unwrap_or_default();
            let bid = number(&quote["bid"]).unwrap_or(price);
            let ask = number(&quote["ask"]).unwrap_or(price);
            json!({"type":"market_snapshot", "data":{"symbol":symbol,"price":price,
                "bid":bid,"ask":ask,"timestamp":Self::clock(&quote["timestamp"])},
                "meta":{"snapshotType":"quote"},"trace":{},"artifacts":{},"stats":{"fields":4}})
        } else {
            let positions: Vec<_> = if positions.is_empty() {
                self.config["positions"].as_array().into_iter().flatten().filter(|position| position.is_object()).collect()
            } else { positions.iter().collect() };
            json!({"type":"market_snapshot", "data":{"positions":positions,"accountId":self.config["accountId"]},
                "meta":{"snapshotType":"account_positions"},"trace":{},"artifacts":{},"stats":{"positions":positions.len()}})
        };
        match self.path {
            "$.data" => snapshot["data"].clone(),
            _ => snapshot,
        }
    }
}

#[cfg(feature = "studio-script")]
impl CodedSignal<'_> {
    fn attach_snapshots(&self, inputs: &mut Value, symbol: &str, ledger: Option<&lifecycle::Ledger<'_>>) {
        for snapshot in &self.snapshots {
            let positions = if snapshot.port == "context" { ledger.map(lifecycle::Ledger::script_positions) } else { None };
            inputs[snapshot.port] = snapshot.project(symbol, positions.as_deref().unwrap_or_default());
        }
    }

    fn feature_row(names: &[String], values: &[ScalarValue], bar: Bar, clock: &Clock<'_>) -> Result<Value> {
        let mut row = serde_json::Map::new();
        for (name, value) in names.iter().zip(values) {
            row.insert(name.clone(), serde_json::to_value(value)?);
        }
        if let Some(index) = row.get_mut("barIndex").and_then(|value| value.as_f64().map(|index| index as usize)) {
            row.insert("barIndex".into(), json!(index));
        }
        let end = DateTime::from_timestamp(bar.end, 0).ok_or_else(|| invalid("invalid Coded Signal bar close"))?;
        row.entry("end").or_insert_with(|| json!(end.to_rfc3339_opts(SecondsFormat::Secs, true)));
        row.entry("eventTime").or_insert_with(|| json!(clock.signal_timestamp));
        row.entry("availableAt").or_insert_with(|| json!(end.to_rfc3339_opts(SecondsFormat::Secs, false)));
        Ok(Value::Object(row))
    }

    fn indicator_row(names: &[String], values: &[ScalarValue], bar: Bar, clock: &Clock<'_>) -> Result<Value> {
        let mut row = Self::feature_row(names, values, bar, clock)?;
        row["timestamp"] = row["eventTime"].clone();
        row["end"] = row["availableAt"].clone();
        if bar.source_flags & CLOSED != 0 { row["isClosed"] = json!(true); }
        if bar.source_flags & CLOSED_PLAIN != 0 { row["closed"] = json!(true); }
        Ok(row)
    }

    fn indicator_metadata(&self, carry: usize, retained: usize) -> Value {
        json!({"indicatorConfig":self.feature_config,"computationPlan":self.computation_plan,
            "incrementalReplayContextRows":carry,"incrementalReplayRetainedRows":retained})
    }

    fn indicator_window(&self, names: &[String], rows: Vec<Vec<ScalarValue>>) -> Value {
        // Column names are invariant across the window. Send them once and
        // reuse the guest's raw market window for the script's artifact view.
        json!({"type":"feature_set","data":{},"meta":self.indicator_metadata(0, 0),
            "artifacts":{"bars":null},"stats":{"rows":rows.len()},"trace":{},
            "__atiFeatureWindow":{"columns":names,"rows":rows}})
    }

    fn input(&self, rows: Vec<Value>, carry: usize, retained: usize, raw_bars: bool,
             transitions: Vec<Value>, checkpoint: Option<Value>) -> Value {
        let latest = rows.last().cloned().unwrap_or_else(|| json!({}));
        let feature_names = latest.as_object().into_iter().flatten().map(|(name, _)| name).collect::<Vec<_>>();
        let is_machine = self.feature_kind == "feature.state_machine";
        let mut meta = self.indicator_metadata(carry, retained.min(rows.len()));
        meta["featureNames"] = json!(feature_names);
        let mut stats = json!({"rows": rows.len()});
        let mut trace = json!({});
        let bars = if self.shared_market_artifact() { Value::Null }
            else if raw_bars { Value::Array(rows.iter().map(Self::raw_artifact_row).collect()) }
            else { Value::Array(rows.clone()) };
        let mut artifacts = json!({"bars": bars});
        if is_machine {
            meta = json!({"featureNames": feature_names, "stateMachineVersion": self.feature_config["version"],
                "windowDslVersion": "window_dsl.v4", "windowRequiresFixedOrigin": false, "requiredWarmup": 0,
                "incrementalReplayContextRows": carry});
            stats["processedRows"] = json!(rows.len().saturating_sub(carry));
            stats["transitions"] = json!(transitions.len());
            trace["transitions"] = json!(transitions);
            artifacts["stateMachineCheckpoints"] = checkpoint.unwrap_or_else(|| json!({}));
        }
        json!({"features": {"type": "feature_set",
            "data": {"symbol": latest["symbol"], "latest": latest, "rows": rows.len(), "featureRows": rows},
            "meta": meta, "trace": trace, "artifacts": artifacts, "stats": stats}})
    }

    fn raw_artifact_row(row: &Value) -> Value {
        let mut raw = RAW_FIELDS.into_iter().filter(|name| *name != "barIndex")
            .filter_map(|name| row.get(name).map(|value| (name.to_owned(), value.clone())))
            .collect::<serde_json::Map<_, _>>();
        raw.insert("end".into(), row["availableAt"].clone());
        Value::Object(raw)
    }

    fn raw_source(&self) -> bool {
        self.feature_kind == "source.market_bars"
    }

    fn shared_market_artifact(&self) -> bool {
        self.market_config.is_some() && self.feature_kind == "feature.indicator_pack"
    }

    fn market_window(&self) -> usize {
        let Some(config) = self.market_config else { return 0; };
        let configured = lifecycle::numeric(&config["lookbackBars"]).unwrap_or(720.0).max(1.0) as usize;
        let warmup = self.computation_plan.as_ref()
            .and_then(|plan| plan["requiredHistory"]["barWarmup"].as_u64()).unwrap_or_default() as usize;
        configured.saturating_add(warmup).max(720)
    }

    fn market_row(bar: Bar, clock: &Clock<'_>) -> Result<Value> {
        let end = DateTime::from_timestamp(bar.end, 0).ok_or_else(|| invalid("invalid Coded Signal bar close"))?;
        let mut row = json!({"timestamp":clock.timestamp,"time":clock.timestamp,"end":end.to_rfc3339_opts(SecondsFormat::Secs, false),
            "symbol":clock.symbol,"timeframe":clock.timeframe,
            "open":bar.open,"high":bar.high,"low":bar.low,"close":bar.close,"volume":bar.volume});
        if bar.source_flags & CLOSED != 0 { row["isClosed"] = json!(true); }
        if bar.source_flags & CLOSED_SNAKE_CASE != 0 || bar.source_flags & CLOSED == 0 {
            row["is_closed"] = json!(true);
        }
        if bar.source_flags & CLOSED_PLAIN != 0 { row["closed"] = json!(true); }
        Ok(row)
    }

    fn at_timestamp(mut rows: Vec<Value>, time: i64) -> Vec<Value> {
        if rows.iter().any(|row| Self::timestamp(row).is_some()) {
            rows.retain(|row| Self::timestamp(row) == Some(time));
        }
        rows
    }

    fn timestamp(row: &Value) -> Option<i64> {
        let value = ["barTime", "bar_time", "time", "ts", "timestamp"].into_iter()
            .find_map(|field| row[field].as_str().map(str::trim).filter(|value| !value.is_empty()))?;
        DateTime::parse_from_rfc3339(value).ok().map(|clock| clock.to_utc())
            .or_else(|| value.replace('T', " ").parse::<chrono::NaiveDateTime>().ok().map(|clock| clock.and_utc()))
            .filter(|clock| clock.timestamp_subsec_nanos() == 0).map(|clock| clock.timestamp())
    }
}

enum FeatureStep<'a> {
    Machine { machine: Machines, observation: Option<feedback::Observation<'a>>, warmup: bool },
    Feedback(feedback::MergeProjection),
    AsOf(asof::Join<'a>),
    RowMerge(row_merge::Merge),
    MultiAssetAlign(multi_asset::Alignment<'a>),
    SyntheticSpread(multi_asset::Spread),
    RollingStatistics(rolling_statistics::RollingStatistics),
    MarketRegime(market_regime::Classifier<'a>),
    VolumeProfile(volume_profile::Profile<'a>),
    Transform { features: Features, warmup: bool },
}

enum FeatureStage<'a> {
    Machine(&'a str, &'a Value),
    Feedback(feedback::Merge),
    AsOf(asof::Definition<'a>),
    RowMerge(row_merge::Plan<'a>),
    MultiAssetAlign(multi_asset::Definition<'a>),
    SyntheticSpread(&'a Value),
    RollingStatistics(&'a Value),
    MarketRegime(market_regime::Classifier<'a>),
    VolumeProfile(volume_profile::Profile<'a>),
    Transform(&'a str, &'a Value),
}

pub(super) fn timeframe_width(timeframe: &str) -> Option<i64> {
    if timeframe == "1d" {
        return Some(86_400);
    }
    let unit = match timeframe.as_bytes().last()? {
        b's' => 1,
        b'm' => 60,
        b'h' => 3600,
        _ => return None,
    };
    let count = &timeframe[..timeframe.len()-1];
    if count.starts_with('0') || !count.bytes().all(|digit|digit.is_ascii_digit()) {
        return None;
    }
    count.parse::<i64>().ok()?.checked_mul(unit).filter(|width|(1..86_400).contains(width))
}

pub(super) fn compile(workflow: &Value) -> Result<Program<'_>> {
    compile_for_request(workflow, &Value::Null, false)
}

pub(super) fn compile_for_request<'a>(workflow: &'a Value, request: &Value, simulation: bool) -> Result<Program<'a>> {
    let graph = WorkflowGraph::compile(workflow)?;
    validate_strategy_inputs(workflow, &request["parameters"]["strategyInputs"])?;
    if simulation && workflow["workflowConfig"]["evaluationMode"] == "vectorized"
        && workflow["nodes"].as_array().into_iter().flatten().filter(|node| node["enabled"] == true)
            .map(|node| &node["config"])
            .any(|config| config["features"].as_array().into_iter().flatten().any(|feature| feature["type"] == "dmi")
                || config["computations"].as_array().into_iter().flatten().any(|computation|
                    computation["condition"]["type"] == "expression" || computation["implementation"]["name"] == "dmi"))
    {
        return Err(invalid("computation_replay_plan_unsupported"));
    }
    let config = |id: &str, kind: &str| -> Result<&Value> {
        let definition = graph.node(id);
        if graph.node_type(id) != kind || definition["enabled"] != true {
            return Err(invalid(format!("expected enabled single-clock node {kind}")));
        }
        Ok(&definition["config"])
    };
    let input = |id: &str, port, path| -> Result<&str> {
        let edge = graph.sole_edge(id, port, path)?;
        if !edge["toInputAlias"].is_null() {
            return Err(invalid("unexpected single-clock input alias"));
        }
        graph.single_input(id, port)
    };
    let output = graph.output();
    if graph.node_type(output) == "decision.agent_signal" {
        return compile_unconfigured_agent(workflow, &graph, output, None);
    }
    let output_config = config(output, "execution.trade_signal_batch")?;
    let projection = graph.incoming(output).first().and_then(|edge| edge["fromPath"].as_str())
        .filter(|path| matches!(*path, "$" | "$.data"))
        .ok_or_else(|| invalid("historical trade signal batch requires a decision projection"))?;
    let mut decision = input(output, "decision", projection)?;
    if graph.node_type(decision) == "decision.agent_signal" && output_config.as_object().is_some_and(|fields| fields.is_empty()) {
        return compile_unconfigured_agent(workflow, &graph, decision, Some(output));
    }
    let mut signal_guards = Vec::new();
    let mut volatility_guard = None;
    let mut trend_guard = None;
    let mut trend_nodes = BTreeSet::new();
    let mut confirmations = Vec::new();
    let mut snapshot_nodes = BTreeSet::new();
    let snapshot_source = |edge: &Value, kind: &str| -> Result<&str> {
        let snapshot = graph.single_input(
            edge["toNodeId"].as_str().expect("validated snapshot destination"),
            edge["toInputKey"].as_str().expect("validated snapshot port"),
        )?;
        config(snapshot, kind)?;
        if !matches!(edge["fromPath"].as_str(), Some("$" | "$.data")) || !edge["when"].is_null()
            || !edge["toInputHandle"].is_null() || !edge["toInputAlias"].is_null() || !graph.incoming(snapshot).is_empty()
        {
            return Err(invalid("historical guard requires a direct snapshot source"));
        }
        Ok(snapshot)
    };
    while matches!(graph.node_type(decision),
        "risk.signal_guardrails" | "risk.volatility_range_gate" | "risk.trend_guardrails" | "risk.runtime_rule")
    {
        let kind = graph.node_type(decision);
        let guard = config(decision, kind)?;
        if !workflow["runtimeSemanticsSpec"].is_null() {
            return Err(invalid("workflow_semantic_owner_conflict"));
        }
        let upstream = if kind == "risk.volatility_range_gate" {
            let valid_inputs = graph.incoming(decision).len() == 2 && graph.incoming(decision).iter().all(|edge| {
                let path = match edge["toInputKey"].as_str() {
                    Some("bars") => "$.data.bars",
                    Some("decision") => "$",
                    _ => return false,
                };
                edge["fromPath"] == path && edge["when"].is_null()
                    && edge["toInputHandle"].is_null() && edge["toInputAlias"].is_null()
            });
            let bars = graph.single_input(decision, "bars")?;
            if !valid_inputs || volatility_guard.replace((bars, guard)).is_some() {
                return Err(invalid("unsupported historical volatility range gate topology"));
            }
            graph.single_input(decision, "decision")?
        } else if kind == "risk.trend_guardrails" {
            if trend_guard.replace(guard).is_some() {
                return Err(invalid("multiple historical trend guards"));
            }
            for edge in graph.incoming(decision) {
                let port = edge["toInputKey"].as_str().unwrap_or_default();
                match port {
                    "market" => { snapshot_nodes.insert(snapshot_source(edge, "source.market_quote")?); continue; }
                    "account" | "context" => { snapshot_nodes.insert(snapshot_source(edge, "source.account_positions")?); continue; }
                    _ => {}
                }
                if !matches!(port, "decision" | "features" | "featuresList" | "trendFeatures" | "trendFeaturesList")
                    || edge["fromPath"] != "$" || !edge["when"].is_null()
                    || (!edge["toInputHandle"].is_null() && !(port == "features"
                        && edge["toInputHandle"] == port && edge["toInputAlias"] == edge["fromNodeId"]))
                {
                    return Err(invalid("historical trend guard requires native feature sources"));
                }
                if port == "decision" { continue; }
                let pack = edge["fromNodeId"].as_str().expect("validated trend feature node");
                config(pack, "feature.indicator_pack")?;
                let source = input(pack, "bars", "$.data.bars")?;
                config(source, "source.market_bars")?;
                confirmations.push((pack, source));
                trend_nodes.extend([pack,source]);
            }
            graph.single_input(decision, "decision")?
        } else {
            if kind == "risk.runtime_rule" {
                let recognized = matches!((guard["scope"].as_str(), guard["type"].as_str()),
                    (Some("order"), Some("max_order_quantity" | "max_notional"))
                    | (Some("position"), Some("max_open_positions" | "max_symbol_position")));
                if !recognized || guard["ruleId"].as_str().is_none_or(str::is_empty) {
                    return Err(invalid("unsupported workflow runtime risk node"));
                }
            }
            let mut ports = BTreeSet::new();
            for edge in graph.incoming(decision) {
                let port = edge["toInputKey"].as_str().unwrap_or_default();
                let path = edge["fromPath"].as_str().unwrap_or_default();
                if !ports.insert(port) || !edge["when"].is_null() || !edge["toInputHandle"].is_null()
                    || !edge["toInputAlias"].is_null()
                {
                    return Err(invalid("unsupported historical signal guardrails edge"));
                }
                let kind = match (port, path) {
                    ("decision", "$" | "$.data") => continue,
                    ("market", "$" | "$.data") => "source.market_quote",
                    ("account", "$" | "$.data") => "source.account_positions",
                    _ => return Err(invalid("unsupported historical signal guardrails input")),
                };
                // Both snapshot guards preserve the upstream historical and runtime signal rows.
                snapshot_nodes.insert(snapshot_source(edge, kind)?);
            }
            graph.single_input(decision, "decision")?
        };
        signal_guards.push(decision);
        decision = upstream;
    }
    let routed = if graph.node_type(decision) == "control.position_ownership_gate" {
        let symbol = workflow["executionProfile"]["symbol"].as_str().ok_or_else(|| invalid("missing routing symbol"))?;
        Some(routing::Definition::discover(&graph,decision,symbol)?)
    } else { None };
    let decision_kind = graph.node_type(decision);
    let is_tracker = decision_kind == "strategy.trend_tracker";
    let enhanced = decision_kind == "decision.ee_signal_engine";
    let scripted = decision_kind == "decision.coded_signal";
    if scripted && (!cfg!(feature = "studio-script") || signal_guards.iter().any(|id| graph.node_type(id) != "risk.signal_guardrails")) {
        return Err(invalid("historical Coded Signal execution is unavailable for this workflow"));
    }
    let decision_config = if routed.is_none() {
        Some(config(decision, if enhanced || scripted || is_tracker { decision_kind } else { "decision.signal_rule_engine" })?)
    } else { None };
    let direct_named = !scripted && !is_tracker && decision_config.is_some_and(|config| config["version"] == "signal_rule_engine.dsl.v3");
    if enhanced && direct_named {
        return Err(invalid("EE Signal Engine does not pass aliased inputs to its decision rules"));
    }
    let raw_bars = is_tracker || scripted && !graph.incoming(decision).iter().any(|edge| edge["toInputKey"] == "features");
    let anchor = if direct_named {
        decision_config.and_then(|config| config["anchorInput"].as_str()).ok_or_else(|| invalid("missing historical decision anchor"))?
    } else if raw_bars { "bars" } else { "features" };
    let mut inputs = BTreeMap::new();
    let mut analysis = None;
    let mut script_market_input = None;
    let mut script_snapshots = BTreeMap::new();
    if let Some(route) = &routed { inputs.insert(anchor,route.anchor); }
    for edge in graph.incoming(decision).iter().filter(|_| routed.is_none()) {
        if enhanced && edge["toInputKey"] == "analysis" {
            if !matches!(edge["fromPath"].as_str(), Some("$" | "$.data")) || !edge["when"].is_null()
                || !edge["toInputAlias"].is_null() || !edge["toInputHandle"].is_null()
                || analysis.replace(edge["fromNodeId"].as_str().expect("validated analysis node")).is_some()
            {
                return Err(invalid("unsupported historical EE analysis input"));
            }
            continue;
        }
        if scripted && !raw_bars && edge["toInputKey"] == "bars" {
            let node = edge["fromNodeId"].as_str().ok_or_else(|| invalid("missing Coded Signal market input"))?;
            if edge["fromPath"] != "$.data.bars" || !edge["when"].is_null()
                || !edge["toInputAlias"].is_null() || !edge["toInputHandle"].is_null()
                || script_market_input.replace(node).is_some()
            {
                return Err(invalid("unsupported Coded Signal market input"));
            }
            continue;
        }
        if scripted && let Some(port @ ("market" | "context")) = edge["toInputKey"].as_str() {
            let kind = if port == "market" { "source.market_quote" } else { "source.account_positions" };
            let path = edge["fromPath"].as_str().unwrap_or_default();
            let node = snapshot_source(edge, kind)?;
            if script_snapshots.insert(port, (path, node)).is_some() {
                return Err(invalid("duplicate Coded Signal snapshot input"));
            }
            snapshot_nodes.insert(node);
            continue;
        }
        let (port, path) = if raw_bars { ("bars", "$.data.bars") } else { ("features", "$") };
        if edge["toInputKey"] != port || edge["fromPath"] != path || !edge["when"].is_null()
            || !edge["toInputHandle"].is_null() {
            return Err(invalid("unsupported historical decision feature input"));
        }
        let alias = if !direct_named { anchor } else {
            edge["toInputAlias"].as_str().filter(|value| !value.is_empty())
                .ok_or_else(|| invalid("historical feature input requires its declared alias"))?
        };
        let node = edge["fromNodeId"].as_str().ok_or_else(|| invalid("missing historical feature input"))?;
        if inputs.insert(alias, node).is_some() {
            return Err(invalid("duplicate historical feature input alias"));
        }
    }
    let anchor_node = *inputs.get(anchor).ok_or_else(|| invalid("missing historical decision anchor input"))?;
    if (scripted || is_tracker) && !(matches!(graph.node_type(anchor_node), "feature.indicator_pack" | "feature.state_machine") && !raw_bars
        || raw_bars && graph.node_type(anchor_node) == "source.market_bars") {
        return Err(invalid("unsupported historical Coded Signal feature contract"));
    }
    let mut upstream = anchor_node;
    let mut stages = Vec::new();
    let mut feedback = false;
    let mut stage_nodes = BTreeSet::new();
    let mut extra_edges = 0;
    let mut merge_nodes = BTreeSet::new();
    let mut market_source = raw_bars.then_some(anchor_node);
    loop {
        match graph.node_type(upstream) {
            "feature.state_machine" => {
                stage_nodes.insert(upstream);
                stages.push(FeatureStage::Machine(upstream, config(upstream, "feature.state_machine")?));
                upstream = input(upstream, "features", "$")?;
            }
            "feature.row_merge" if !feedback && graph.incoming(upstream).iter().any(|edge|
                graph.node_type(edge["fromNodeId"].as_str().expect("validated source")) == "source.execution_feedback") => {
                config(upstream, "feature.row_merge")?;
                stage_nodes.insert(upstream);
                let (primary, merge) = feedback::Merge::compile_node(&graph, upstream)?;
                stages.push(FeatureStage::Feedback(merge));
                upstream = primary;
                feedback = true;
            }
            "feature.row_merge" => {
                config(upstream,"feature.row_merge")?;
                stage_nodes.insert(upstream);
                let (primary, definition, branches) = row_merge::Plan::compile(&graph,upstream)?;
                extra_edges += graph.incoming(upstream).len() - 1;
                merge_nodes.extend(branches);
                stages.push(FeatureStage::RowMerge(definition));
                upstream = primary;
            }
            "feature.asof_join" => {
                config(upstream, "feature.asof_join")?;
                stage_nodes.insert(upstream);
                let (primary, definition, sources) = asof::Definition::compile(&graph, upstream)?;
                extra_edges += sources.len() / 2;
                extra_edges += sources.iter().step_by(2).filter(|id| !stage_nodes.contains(**id)).count();
                stage_nodes.extend(sources);
                stages.push(FeatureStage::AsOf(definition));
                upstream = primary;
            }
            "feature.computation_transform" => {
                stage_nodes.insert(upstream);
                stages.push(FeatureStage::Transform(upstream, config(upstream, "feature.computation_transform")?));
                upstream = input(upstream, "features", "$")?;
            }
            "feature.rolling_statistics" => {
                stage_nodes.insert(upstream);
                stages.push(FeatureStage::RollingStatistics(config(upstream, "feature.rolling_statistics")?));
                upstream = input(upstream, "features", "$")?;
            }
            "feature.multi_asset_align" => {
                config(upstream, "feature.multi_asset_align")?;
                stage_nodes.insert(upstream);
                let (primary, definition, branches) = multi_asset::Definition::compile(&graph, upstream)?;
                extra_edges += graph.incoming(upstream).len() - 1;
                merge_nodes.extend(branches);
                stages.push(FeatureStage::MultiAssetAlign(definition));
                upstream = primary;
            }
            "feature.synthetic_spread" => {
                stage_nodes.insert(upstream);
                stages.push(FeatureStage::SyntheticSpread(config(upstream, "feature.synthetic_spread")?));
                upstream = input(upstream, "aligned", "$")?;
            }
            "feature.volume_profile" => {
                config(upstream, "feature.volume_profile")?;
                stage_nodes.insert(upstream);
                let (primary, detail, profile) = volume_profile::Profile::compile(&graph, upstream)?;
                market_source = Some(primary);
                if let Some(detail) = detail {
                    merge_nodes.insert(detail);
                    extra_edges += 1;
                }
                stages.push(FeatureStage::VolumeProfile(profile));
                break;
            }
            "feature.market_regime_classifier" => {
                config(upstream, "feature.market_regime_classifier")?;
                stage_nodes.insert(upstream);
                let (primary, classifier, context_sources) = market_regime::Classifier::compile(&graph, upstream)?;
                extra_edges += graph.incoming(upstream).len() - 1;
                merge_nodes.extend(context_sources);
                stages.push(FeatureStage::MarketRegime(classifier));
                if graph.node_type(primary) == "source.market_bars" {
                    market_source = Some(primary);
                    break;
                }
                upstream = primary;
            }
            _ => break,
        }
    }
    let source_node = if let Some(source) = market_source { source } else { input(upstream, "bars", "$.data.bars")? };
    let source_config = config(source_node, "source.market_bars")?;
    if script_market_input.is_some_and(|node| node != source_node) {
        return Err(invalid("Coded Signal raw bars and features require the same market source"));
    }
    extra_edges += usize::from(script_market_input.is_some()) + script_snapshots.len();
    let (symbol, timeframe) = if is_tracker { asof::trend_source(source_config)? }
        else { asof::source_identity(source_config)? };
    let width = timeframe_width(timeframe).expect("validated native market resolution");
    let shared_features = usize::from(stage_nodes.contains(upstream));
    let mut counted: BTreeSet<_> = stage_nodes.iter().copied().chain([output, upstream, source_node])
        .chain(signal_guards.iter().copied()).collect();
    if let Some(analysis) = analysis {
        // The EE node mutates its scalar summary and preserves its historical
        // signal rows. Studio replay consumes those rows through the batch.
        let kind = graph.node_type(analysis);
        config(analysis, kind)?;
        let edges = graph.incoming(analysis);
        let content = graph.single_input(analysis, "content")?;
        config(content, "content.news_fetch")?;
        let input_count = match kind {
            "analysis.news_sentiment" => 1,
            "analysis.market_regime" if graph.single_input(analysis, "bars")? == source_node => 2,
            _ => return Err(invalid("unsupported historical EE analysis node")),
        };
        if edges.len() != input_count || !graph.incoming(content).is_empty()
            || edges.iter().any(|edge| !edge["when"].is_null() || !edge["toInputAlias"].is_null()
                || !edge["toInputHandle"].is_null()
                || !matches!(edge["fromPath"].as_str(), Some("$" | "$.data" | "$.data.bars" | "$.data.items")))
        {
            return Err(invalid("unsupported historical EE analysis topology"));
        }
        counted.extend([analysis, content]);
        extra_edges += 1 + edges.len();
    }
    if let Some(route) = &routed { counted.extend(route.nodes.iter().copied()); } else { counted.insert(decision); }
    for node in merge_nodes {
        if counted.insert(node) {
            extra_edges += graph.incoming(node).len();
        } else if graph.node_type(node) != "source.market_bars" {
            return Err(invalid("unsupported alias of an existing historical branch"));
        }
    }
    let feature_config = market_source.is_none().then(|| config(upstream, "feature.indicator_pack")).transpose()?;
    let features = match feature_config {
        Some(config) => Features::compile(config, width)?.for_node(upstream),
        None => Features::compile(&json!({"version":"indicator_pack.v2"}), width)?,
    };
    let other_inputs = inputs.iter().filter(|(_, node)| **node != anchor_node).map(|(&alias, &node)| (alias, node));
    let named_features = if other_inputs.clone().any(|(_, node)| graph.node_type(node) != "feature.indicator_pack") {
        if !stages.is_empty() || graph.node_type(anchor_node) != "feature.indicator_pack" {
            return Err(invalid("named historical feature graph requires a primary indicator anchor"));
        }
        let (branches, nodes) = named_features::NamedFeatures::compile(&graph, source_node, width,
            anchor_node, &features.names, other_inputs)?;
        for node in nodes {
            if !counted.insert(node) { return Err(invalid("unsupported alias of a historical feature node")); }
            extra_edges += graph.incoming(node).len();
        }
        Some(branches)
    } else { None };
    let mut extras = Vec::new();
    let mut extra_packs = BTreeSet::new();
    for (alias, node) in inputs.iter().filter(|(_, node)| named_features.is_none() && **node != anchor_node)
        .map(|(&alias, &node)| (alias, node)) {
        if !extra_packs.insert(node) || counted.contains(node) {
            return Err(invalid("unsupported shared branch in named historical feature inputs"));
        }
        let features = config(node, "feature.indicator_pack")?;
        let source = input(node, "bars", "$.data.bars")?;
        let branch_source = config(source, "source.market_bars")?;
        if !graph.incoming(source).is_empty() || asof::source_identity(branch_source)? != (symbol,timeframe) {
            return Err(invalid("named historical feature inputs require the same primary bar clock"));
        }
        counted.extend([node, source]);
        extras.push((alias, Features::compile(features,width)?.for_node(node)));
    }
    for node in trend_nodes {
        if counted.insert(node) { extra_edges += graph.incoming(node).len(); }
    }
    counted.extend(snapshot_nodes);
    let node_count = counted.len() + usize::from(feedback);
    let decision_edges = routed.as_ref().map_or(if raw_bars { 2 } else { 3 }, |route| 2 + route.edges);
    let guard_edges = signal_guards.iter().map(|node| graph.incoming(node).len()).sum::<usize>();
    let edge_count = decision_edges + guard_edges + stages.len() + usize::from(feedback) + extra_edges - shared_features
        + inputs.len().saturating_sub(1) + extras.len();
    let evaluation = &workflow["workflowConfig"];
    let stateful = evaluation["stateful"] == true && evaluation["evaluationMode"] == "stateful_bar";
    if stateful && script_market_input.is_some() && graph.node_type(anchor_node) != "feature.indicator_pack" {
        return Err(invalid("unsupported stateful Coded Signal with both raw bars and features"));
    }
    let evaluation_supported = if stateful {
        !matches!(evaluation["runtimeMode"].as_str(), Some("live" | "paper"))
            && !matches!(workflow["executionProfile"]["mode"].as_str(), Some("live" | "paper"))
    } else {
        !feedback && (evaluation["evaluationMode"].is_null() || evaluation["evaluationMode"] == "vectorized")
    };
    let timezone = workflow["executionProfile"]["timezone"].as_str().unwrap_or_default();
    let supported_timezone = if !request["execution"]["cryptoMarket"].is_null() { timezone == "UTC" }
        else if routed.is_some() { timezone.parse::<chrono_tz::Tz>().is_ok() }
        else { timezone == "America/New_York" };
    let enabled_node_count = workflow["nodes"].as_array().expect("validated workflow nodes")
        .iter().filter(|node| node["enabled"] != false).count();
    let enabled_destination_edges = workflow["edges"].as_array().expect("validated workflow edges")
        .iter().filter(|edge| graph.node(edge["toNodeId"].as_str().expect("validated edge"))["enabled"] != false).count();
    if enabled_node_count != node_count || enabled_destination_edges != edge_count
        || !graph.incoming(source_node).is_empty()
        || !evaluation_supported || routed.is_some() && (!stateful || feedback)
        || !supported_timezone
        || (output_config.as_object().is_none_or(|config| !config.is_empty())
            && !(is_tracker && output_config == &json!({"mode":"research","publish":true})
                && workflow["workflowConfig"]["liveTradingEnabled"] == false
                && workflow["executionProfile"]["mode"] == "research"))
    {
        return Err(invalid("unsupported single-clock historical workflow topology"));
    }

    let mut names = features.names.clone();
    let mut steps = Vec::with_capacity(stages.len());
    let mut warmup = true;
    for stage in stages.into_iter().rev() {
        steps.push(match stage {
            FeatureStage::Machine(id, config) => {
                let machine = Machines::compile(id, config, &names)?;
                if let Some(FeatureStep::Feedback(projection)) = steps.last() {
                    warmup = steps.len() == 1 && projection.supports_warmup(machine.input_slots());
                }
                if machine.position_context && !stateful {
                    return Err(invalid("execution position context requires stateful historical evaluation"));
                }
                warmup &= !machine.position_context;
                machine.extend_output_fields(&mut names);
                let observation = stateful.then(|| feedback::Observation::new(id, machine.export_slots(), &names)).flatten();
                FeatureStep::Machine { machine, observation, warmup }
            }
            FeatureStage::Feedback(merge) => {
                let (selected, projection) = merge.project(&names)?;
                names = selected;
                FeatureStep::Feedback(projection)
            }
            FeatureStage::AsOf(definition) => {
                let (joined, projection) = definition.bind((symbol, timeframe), &names)?;
                names = joined;
                FeatureStep::AsOf(projection)
            }
            FeatureStage::RowMerge(definition) => {
                let (merged, projection) = definition.project(&names,(symbol,timeframe),width)?;
                names = merged;
                FeatureStep::RowMerge(projection)
            }
            FeatureStage::RollingStatistics(config) => {
                FeatureStep::RollingStatistics(rolling_statistics::RollingStatistics::compile(config, &mut names)?)
            }
            FeatureStage::MultiAssetAlign(definition) => {
                FeatureStep::MultiAssetAlign(definition.bind(&mut names)?)
            }
            FeatureStage::SyntheticSpread(config) => {
                FeatureStep::SyntheticSpread(multi_asset::Spread::compile(config, &mut names)?)
            }
            FeatureStage::VolumeProfile(profile) => {
                names.extend(profile.columns().map(str::to_owned));
                FeatureStep::VolumeProfile(profile)
            }
            FeatureStage::MarketRegime(classifier) => {
                names.truncate(RAW_FIELDS.len());
                names.extend(market_regime::COLUMNS.into_iter().map(str::to_owned));
                FeatureStep::MarketRegime(classifier)
            }
            FeatureStage::Transform(id, config) => {
                warmup &= !matches!(steps.last(), Some(FeatureStep::Feedback(_)));
                let transform = Features::compile_computations(config, width, names, true)?.for_node(id);
                names = transform.names.clone();
                FeatureStep::Transform { features: transform, warmup }
            }
        });
    }
    let causal_source = source_config["requireCausalSourceClocks"] == true;
    let causal_availability = causal_source && feature_config.is_some_and(|config| config["preserveSourceAvailability"] == true);
    let mut variables = request["parameters"]["workflowVariables"].as_object().cloned().unwrap_or_default();
    variables.extend(serde_json::Map::from_iter([
        ("runtimeMode".to_owned(), json!("backtest")),
        ("symbol".to_owned(), json!(symbol)),
        ("timeframe".to_owned(), json!(timeframe)),
        ("timezone".to_owned(), json!(timezone)),
    ]));
    if simulation {
        variables.insert("simulationReplay".into(), json!(true));
    }
    let anchor_width = names.len();
    let mut layouts: BTreeMap<String,Vec<String>> = inputs.iter().filter(|(_, node)| **node == anchor_node)
        .map(|(&alias, _)| (alias.to_owned(),names.clone())).collect();
    let mut additional_features = Vec::with_capacity(extras.len());
    for (alias, branch) in extras {
        let mut layout = vec![String::new(); names.len()];
        layout.extend(branch.names.iter().cloned());
        names.extend(branch.names.iter().map(|field| format!("{alias}.{field}")));
        layouts.insert(alias.to_owned(),layout);
        additional_features.push(branch);
    }
    if let Some(branches) = &named_features {
        for (alias, branch) in branches.outputs() {
            let mut layout = vec![String::new(); names.len()];
            layout.extend_from_slice(branch);
            names.extend(branch.iter().map(|field| format!("{alias}.{field}")));
            layouts.insert(alias.to_owned(), layout);
        }
    }
    let variables = Value::Object(variables);
    let tracker = if is_tracker {
        // The legacy tracker uses exactly two independent, closed HMA
        // confirmations. Reject ambiguous wiring and incompatible pack lengths.
        let mut frames = BTreeSet::new();
        for (pack, source) in confirmations {
            let cfg = config(pack, "feature.indicator_pack")?;
            let (asset, frame) = asof::trend_source(config(source, "source.market_bars")?)?;
            if asset != symbol || !frames.insert(frame) || !graph.incoming(source).is_empty()
                || cfg.get("hmaLen").is_some_and(|v| v.as_u64() != Some(55))
                || cfg.get("timeframe").is_some_and(|v| v != frame) {
                return Err(invalid("unsupported TrendTracker confirmation input"));
            }
        }
        if frames != BTreeSet::from(["1h", "1d"]) || trend_guard.is_none() || symbol != "MNQ" || timeframe != "5m" || feedback
            || graph.incoming(decision).iter().any(|edge| !edge["toInputAlias"].is_null()) {
            return Err(invalid("unsupported historical TrendTracker topology"));
        }
        Some(trend_tracker::Tracker::compile(config(decision, decision_kind)?, width)?)
    } else { None };
    let rules = decision_config.filter(|_| !scripted && !is_tracker)
        .map(|config| DecisionRules::compile(config, &layouts, stateful, causal_availability, &variables)).transpose()?;
    let router = routed.map(|route| route.bind(&names,&variables,
        workflow["workflowId"].as_str().ok_or_else(|| invalid("missing routed workflow identity"))?)).transpose()?;
    if feedback {
        rules.as_ref().ok_or_else(|| invalid("execution feedback requires native producer identity"))?.check_feedback_identity()?;
    }
    let lifecycle = workflow["tradePlan"].as_object().is_none_or(|plan| plan.is_empty())
        && workflow["runtimeSpecs"].as_object().is_some_and(|specs| {
            specs.keys().all(|key| matches!(key.as_str(), "riskSpec" | "eeSpec"))
        });
    let volatility_gate = if let Some((bar_source, guard)) = volatility_guard {
        if bar_source != source_node || stateful || router.is_some() {
            return Err(invalid("historical volatility range gate requires vectorized primary bars"));
        }
        volatility_gate::Gate::compile(guard, width)?
    } else { None };
    let trend_guard = trend_guard.map(|guard| {
        if stateful || router.is_some() {
            return Err(invalid("historical trend guard requires vectorized decisions"));
        }
        trend_guard::Guard::compile(workflow, guard, (symbol,timeframe))
    }).transpose()?;
    let program = Program { symbol, timeframe, width, features, additional_features, named_features, anchor_width,
        steps, names, rules, router, lifecycle, feedback, stateful, volatility_gate, tracker, trend_guard, matching_minutes: None,
        #[cfg(feature = "studio-script")]
        coded_signal: scripted.then(|| {
            let projection = if signal_guards.iter().any(|id| {
                graph.incoming(id).iter().any(|edge| edge["toInputKey"] == "decision" && edge["fromPath"] == "$.data")
            }) { "$.data" } else { projection };
            let feature_kind = graph.node_type(anchor_node);
            let feature_config = &graph.node(anchor_node)["config"];
            let checkpoint_hash = (feature_kind == "feature.state_machine").then(|| {
                let version = if feature_config["marketClockContext"].is_null() { "window_dsl.v4:" }
                    else { "window_dsl.v4:bar_clock.v1:" };
                let config = super::ml_projection::canonical_utf8(feature_config)?;
                Ok::<_, Box<dyn std::error::Error>>(format!("{:x}", Sha256::digest(format!("{version}{config}").as_bytes())))
            }).transpose()?;
            Ok::<_, Box<dyn std::error::Error>>(CodedSignal {
                config: decision_config.expect("enabled scripted decision"), projection, feature_kind,
                feature_node_id: anchor_node, feature_config, checkpoint_hash, computation_plan: None,
                market_config: (raw_bars || script_market_input.is_some()).then_some(source_config),
                retained_feature_rows: 0,
                snapshots: script_snapshots.into_iter().map(|(port, (path, node))|
                    CodedSnapshot { port, path, config:&graph.node(node)["config"] }).collect(),
            })
        }).transpose()?,
    };
    if let Some(universe) = workflow["universeSpec"]["symbols"].as_array()
        && program.context_sources().iter().any(|(symbol, _)| !universe.iter().any(|asset| asset == symbol))
    {
        return Err(invalid("historical observation source is outside the workflow universe"));
    }
    Ok(program)
}

pub(super) fn validate_strategy_inputs(workflow: &Value, inputs: &Value) -> Result<()> {
    let Some(inputs) = inputs.as_object().filter(|inputs| !inputs.is_empty()) else { return Ok(()); };
    let nodes = workflow["nodes"].as_array().ok_or_else(|| invalid("missing historical workflow nodes"))?;
    for node in nodes.iter().filter(|node| node["enabled"] != false) {
        let kind = node["type"].as_str().unwrap_or_default();
        let keys: &[&str] = match kind {
            "source.market_bars" => &["bars", "bar", "symbol", "timeframe", "barsBySubscription"],
            "source.market_quote" => &["quote"],
            "source.account_positions" => &["positions"],
            "feature.state_machine" | "feature.execution_feedback" | "source.execution_feedback" => &[
                "executionFeedbackSnapshot", "executionPositionContextSnapshot", "entryCapacitySnapshot", "bar",
            ],
            "source.position_context" => &["positionContext", "position", "bar"],
            // The supported EE analysis consumers alter the scalar decision
            // summary. Historical execution uses the retained vector rows.
            "content.news_fetch" => continue,
            _ => continue,
        };
        let node_override = kind.starts_with("source.")
            && node["nodeId"].as_str().is_some_and(|id| inputs.contains_key(id));
        if node_override || keys.iter().any(|key| inputs.contains_key(*key)) {
            return Err(invalid("RUST_STUDIO_STRATEGY_INPUT_OVERRIDES_HISTORICAL_SOURCE"));
        }
    }
    Ok(())
}

fn compile_unconfigured_agent<'a>(
    workflow: &'a Value, graph: &WorkflowGraph<'a>, decision: &'a str, batch: Option<&'a str>,
) -> Result<Program<'a>> {
    let node = graph.node(decision);
    let config = &node["config"];
    if node["enabled"] != true || config["version"] != "agent_signal.v1"
        || config["decisionContract"] != "decision.agent_signal.v1"
        || config["prompt"].as_str().is_none_or(|prompt| prompt.trim().is_empty())
        || !workflow["runtimeSemanticsSpec"].is_null()
    {
        return Err(invalid("invalid Studio historical Agent Signal configuration"));
    }
    let source = graph.single_input(decision, "bars")?;
    let mut nodes = BTreeSet::from([source, decision]);
    nodes.extend(batch);
    for edge in graph.incoming(decision) {
        let from = edge["fromNodeId"].as_str().expect("validated workflow source");
        let path = edge["fromPath"].as_str();
        let valid = match edge["toInputKey"].as_str() {
            Some("bars") => matches!(path, Some("$" | "$.data" | "$.data.bars")) && from == source,
            Some("position" | "context") => {
                matches!(path, Some("$" | "$.data")) && graph.node_type(from) == "source.account_positions"
                    && graph.node(from)["enabled"] == true && graph.incoming(from).is_empty()
                    && nodes.insert(from)
            }
            _ => false,
        };
        if !valid || !edge["when"].is_null() || !edge["toInputAlias"].is_null() || !edge["toInputHandle"].is_null() {
            return Err(invalid("unsupported Studio historical Agent Signal input"));
        }
    }
    if graph.node_type(source) != "source.market_bars" || graph.node(source)["enabled"] != true
        || !graph.incoming(source).is_empty()
        || workflow["nodes"].as_array().expect("validated nodes").iter().any(|node| {
            node["enabled"] != false && !nodes.contains(node["nodeId"].as_str().expect("validated node identity"))
        })
    {
        return Err(invalid("unsupported Studio historical Agent Signal workflow"));
    }
    let (symbol, timeframe) = asof::source_identity(&graph.node(source)["config"])?;
    let width = timeframe_width(timeframe).expect("validated native market resolution");
    let features = Features::compile(&json!({"version":"indicator_pack.v2"}), width)?;
    let names = features.names.clone();
    // Studio's historical runners have no agent provider, so this node returns
    // HOLD for every bar. The trading service owns the configured provider.
    Ok(Program {
        symbol, timeframe, width, features, additional_features: Vec::new(), named_features: None, anchor_width: names.len(),
        steps: Vec::new(), names, rules: None, router: None, lifecycle: true, feedback: false,
        stateful: workflow["workflowConfig"]["evaluationMode"] == "stateful_bar",
        volatility_gate: None, tracker: None, trend_guard: None, matching_minutes: None,
        #[cfg(feature = "studio-script")]
        coded_signal: None,
    })
}

fn execute(
    fixture: &Path, workflow: &Path, output: &Path, mode: Option<SignalTraceTask<'_>>,
    report: Option<(&report::Plan, bool, Instant)>,
) -> Result<()> {
    let workflow: Value = serde_json::from_slice(&fs::read(workflow)?)?;
    let manifest_bytes = fs::read(fixture.join("manifest.json"))?;
    let manifest: Manifest = serde_json::from_slice(&manifest_bytes)?;
    if manifest.schema != "ati-recorded-mtf-replay.v1" {
        return Err(invalid("unexpected single-clock recorded manifest version"));
    }
    let mut program = match report {
        Some((plan, _, _)) => compile_for_request(&workflow, &plan.request, matches!(plan.task()?, Task::Simulation))?,
        None => compile(&workflow)?,
    };
    if report.is_none() && (program.volatility_gate.is_some() || program.trend_guard.is_some()) {
        return Err(invalid("historical workflow guards require Studio execution terms"));
    }
    #[cfg(feature = "studio-script")]
    if report.is_none() && program.coded_signal.is_some() {
        return Err(invalid("Coded Signal replay requires Studio execution terms"));
    }
    if program.symbol != manifest.symbol {
        return Err(invalid("single-clock source differs from recorded market data"));
    }
    let fingerprint = manifest.sources.get(program.timeframe)
        .ok_or_else(|| invalid("independent recorded timeframe is missing"))?;
    let width = program.width;
    let (score_start, input_end) = report.map_or(Ok((manifest.score_start, fingerprint.end_exclusive - width)), |(plan, _, _)| {
        plan.check_source(program.source())?;
        plan.window(&manifest, &workflow)
    })?;
    let bars = read(&fixture.join(format!("{}.arrow", program.timeframe)), fingerprint, width, input_end + width)?;
    for (symbol, timeframe) in program.context_sources() {
        if symbol != manifest.symbol {
            return Err(invalid("this recorded fixture contains only one symbol"));
        }
        let fingerprint = manifest.sources.get(timeframe)
            .ok_or_else(|| invalid("independent recorded ASOF timeframe is missing"))?;
        let width = timeframe_width(timeframe).expect("validated ASOF timeframe");
        let context_end = program.context_end((symbol, timeframe), input_end);
        let rows = read(&fixture.join(format!("{timeframe}.arrow")), fingerprint, width,
            (context_end + width).min(fingerprint.end_exclusive))?;
        program.bind_context((symbol, timeframe), &Arc::from(rows));
    }
    let digest = format!("{:x}", Sha256::digest(manifest_bytes));
    if let Some((plan, report_only, started)) = report {
        let ledger = program.ledger(&workflow, score_start, plan.mode(), plan.execution, plan.risk_enabled(),
            super::historical::task_exit_rules(&plan.request, &workflow)?.as_ref())?;
        let capture = report::Capture::new(output, plan, score_start, input_end, report_only, super::studio::trace::DEFAULT_LIMIT)?;
        let input = program.replay_report(&workflow, bars.into_iter().map(|bar| Ok(bar.into())), ledger, capture, plan, score_start, digest, None)?;
        return studio::build(input, output, plan.task()?, report_only, started, true, None, None);
    }
    let lower = match mode {
        Some(SignalTraceTask::Simulation { input_start }) => input_start,
        _ => None,
    };
    let mut ledger = mode.map(|task| program.ledger(&workflow, score_start, task, Execution::default(), true, None)).transpose()?;
    let mut writer = BufWriter::new(File::options().write(true).create_new(true).open(output)?);
    let bars: Vec<_> = bars.into_iter().filter(|bar| lower.is_none_or(|start| bar.start >= start)).collect();
    for movement in program.directional_kernels() {
        movement.initialize(&bars);
    }
    let count = bars.len();
    if program.stateful && ledger.is_none() {
        return Err(invalid("stateful replay requires a native historical execution owner"));
    }
    let mut scored = 0;
    let mut decision_rows = 0;
    let mut history = VecDeque::new();
    let history_capacity = program.history_capacity();
    for (index, bar) in bars.into_iter().enumerate() {
        let clock = Clock::new(bar, program.symbol, program.timeframe)?;
        let warmup = bar.start < score_start;
        let snapshot = (!warmup).then(|| ledger.as_mut().and_then(lifecycle::Ledger::feedback_snapshot)).flatten();
        let opened = ledger.as_mut().map(|ledger| ledger.open_bar(bar)).transpose()?;
        let position = (!warmup && program.stateful).then(|| ledger.as_ref().map(lifecycle::Ledger::position_snapshot)).flatten();
        let (row, transitions) = program.features_at(bar, &clock, index, snapshot.as_ref(), position, true)?;
        let signals = if row.is_empty() || program.stateful && warmup {
            Vec::new()
        } else {
            let signal_index = program.signal_index(decision_rows, scored);
            if let Some(route) = &mut program.router {
                route.select(&row,&clock,bar,ledger.as_ref().and_then(lifecycle::Ledger::route_position),position)?;
            }
            program.signals(&row, &clock, bar.close, signal_index, &history)
        };
        let values: BTreeMap<_, _> = if program.stateful && warmup {
            BTreeMap::new()
        } else {
            program.names.iter().zip(&row).skip(RAW_FIELDS.len()).collect()
        };
        let mut receipt = serde_json::json!({
            "timestamp": clock.timestamp, "time": clock.local_time, "barIndex": index,
            "features": values, "transitions": transitions, "signals": signals,
        });
        if let Some(snapshot) = &snapshot {
            receipt["executionFeedback"] = snapshot.evidence();
        }
        if let Some((ledger, open)) = ledger.as_mut().zip(opened) {
            let admitted = if program.flat_gate() && ledger.gate_blocked() {
                signals.into_iter().filter(|signal| !matches!(signal.action, "BUY" | "SELL")).collect()
            } else { signals };
            let lifecycle = ledger.close_bar(bar, open, admitted, index + 1 == count)?;
            receipt["events"] = serde_json::json!(lifecycle.events);
            receipt["trades"] = serde_json::json!(lifecycle.trades);
            if let Some(observations) = lifecycle.observations {
                receipt["accountObservations"] = serde_json::to_value(observations)?;
            }
            if let Some(days) = lifecycle.days {
                receipt["dataDayEquity"] = serde_json::json!(days.rows);
                receipt["dataDayEquityContract"] = days.contract;
            }
        }
        json_line(&mut writer, receipt)?;
        decision_rows += usize::from(!row.is_empty());
        program.retain_decision_row(&mut history, history_capacity, bar, row, warmup);
        scored += usize::from(!warmup);
    }
    writer.flush()?;
    Ok(())
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct PortfolioRoute {
    pub(super) route_key: String,
    pub(super) route_episode_id: String,
    pub(super) producer_node_id: String,
}

pub(super) struct PortfolioSignal {
    pub(super) action: &'static str,
    pub(super) price: f64,
    pub(super) feedback_reference: Option<String>,
    pub(super) route: Option<PortfolioRoute>,
}

pub(super) struct PortfolioHolding {
    pub(super) side: Side,
    pub(super) quantity: f64,
    pub(super) route: Option<PortfolioRoute>,
}

pub(super) struct PortfolioReplay<'workflow> {
    program: Program<'workflow>,
    feedback: Option<feedback::Ledger>,
    snapshot: Option<feedback::Snapshot>,
    history: VecDeque<(Bar, Vec<ScalarValue>)>,
    history_capacity: usize,
    warmup_count: usize,
}

impl<'workflow> PortfolioReplay<'workflow> {
    pub(super) fn new(mut program: Program<'workflow>, bars: &[Bar], start: i64) -> Result<Self> {
        #[cfg(feature = "studio-script")]
        if program.coded_signal.is_some() {
            return Err(invalid("shared Studio position replay does not bind a Coded Signal runtime"));
        }
        if program.volatility_gate.is_some() || program.trend_guard.is_some() {
            return Err(invalid("shared Studio stateful execution requires a supported feedback graph"));
        }
        for movement in program.directional_kernels() {
            movement.initialize(bars);
        }
        let warmup_count = bars.partition_point(|bar| bar.start < start);
        let history_capacity = program.history_capacity();
        let mut history = VecDeque::new();
        for (index, &bar) in bars[..warmup_count].iter().enumerate() {
            let clock = Clock::new(bar, program.symbol, program.timeframe)?;
            let (row, _) = program.features_at(bar, &clock, index, None, None, false)?;
            program.retain_decision_row(&mut history, history_capacity, bar, row, true);
        }
        let feedback = program.feedback.then(feedback::Ledger::default);
        Ok(Self { program, feedback, snapshot:None, history, history_capacity, warmup_count })
    }

    pub(super) fn begin_bar(&mut self) {
        self.snapshot = self.feedback.as_mut().map(feedback::Ledger::begin_bar);
    }

    pub(super) fn confirm_entry(&mut self, order: &str, reference: Option<&str>) -> Result<()> {
        if let Some(feedback) = &mut self.feedback {
            let reference = reference.filter(|reference| feedback::valid_reference(reference))
                .ok_or_else(|| invalid("shared Studio fill has no workflow feedback reference"))?;
            feedback.applied_entry(order, reference);
        }
        Ok(())
    }

    pub(super) fn at_close(&mut self, bar: Bar, scored: usize, holding: Option<&PortfolioHolding>,
                           pending_entry: bool, pending_exit: bool) -> Result<Vec<PortfolioSignal>> {
        let requires_closed = self.program.steps.iter().any(|step| matches!(step,
            FeatureStep::Machine { machine, .. } if machine.position_context));
        if requires_closed && bar.source_flags & (CLOSED | CLOSED_SNAKE_CASE | CLOSED_PLAIN) == 0 {
            return Err(invalid("execution_position_closed_bar_required"));
        }
        let clock = Clock::new(bar, self.program.symbol, self.program.timeframe)?;
        let index = self.warmup_count + scored;
        let quantity = holding.map_or(0.0, |holding| holding.quantity);
        let position = lifecycle::PositionSnapshot { quantity, pending_entry, pending_exit };
        let (row, _) = self.program.features_at(bar, &clock, index, self.snapshot.as_ref(), Some(position), false)?;
        if let Some(router) = &mut self.program.router && !row.is_empty() {
            let routing_position = holding.map(|holding| routing::Position { side:holding.side,
                owner:holding.route.as_ref().map(|route|routing::Ownership {
                    key:route.route_key.clone(), episode:route.route_episode_id.clone(),
                }),
            });
            router.select(&row, &clock, bar, routing_position, Some(position))?;
        }
        let signal_index = self.program.signal_index(index, scored);
        let mut signals = self.program.signals(&row, &clock, bar.close, signal_index, &self.history);
        if self.program.flat_gate() && (quantity != 0.0 || pending_entry || pending_exit) {
            signals.retain(|signal| !matches!(signal.action, "BUY" | "SELL"));
        }
        let signals = signals.into_iter().map(|signal| PortfolioSignal {
            action:signal.action, price:signal.entry_price,
            feedback_reference:signal.metadata.as_ref().and_then(|metadata|metadata.get("executionFeedbackRef"))
                .and_then(|reference|match reference.as_scalar() {
                    Scalar::Text(value) => Some(value.to_owned()),
                    _ => None,
                }),
            route:signal.route_key.zip(signal.route_episode_id).zip(signal.producer_node_id)
                .map(|((key, episode), producer)| PortfolioRoute {
                    route_key:key.to_owned(), route_episode_id:episode.to_owned(), producer_node_id:producer.to_owned(),
                }),
        }).collect();
        self.program.retain_decision_row(&mut self.history, self.history_capacity, bar, row, false);
        Ok(signals)
    }
}

impl<'workflow> Program<'workflow> {
    pub(super) fn stateful_portfolio(&self) -> bool { self.stateful }

    fn flat_gate(&self) -> bool { self.rules.as_ref().is_some_and(|rules| rules.flat_gate) }

    fn history_capacity(&self) -> usize {
        self.rules.as_ref().map_or(0, |rules| rules.history_capacity(self.stateful))
    }

    fn signals<'a>(&'a self, row: &'a [ScalarValue], clock: &'a Clock<'_>, close: f64, index: usize,
        history: &VecDeque<(Bar, Vec<ScalarValue>)>) -> Vec<decision::Signal<'a>> {
        if row.is_empty() { return Vec::new(); }
        if let Some(router) = &self.router { router.signals(row,clock,close) }
        else { self.rules.as_ref().map_or_else(Vec::new, |rules| rules.signals(row,clock,close,index,history)) }
    }

    fn retain_decision_row(&self, history: &mut VecDeque<(Bar, Vec<ScalarValue>)>, capacity: usize,
                           bar: Bar, row: Vec<ScalarValue>, warmup: bool) {
        if capacity > 0 && (!warmup || !self.stateful
            || self.named_features.as_ref().is_some_and(named_features::NamedFeatures::has_machines)
            || matches!(self.steps.last(), Some(FeatureStep::Machine { warmup: true, .. })))
            && row.len() == self.names.len()
        {
            if history.len() == capacity { history.pop_back(); }
            history.push_front((bar, row));
        }
    }

    pub(super) fn context_sources(&self) -> BTreeSet<asof::Source<'workflow>> {
        let mut sources = BTreeSet::new();
        for step in &self.steps {
            match step {
                FeatureStep::AsOf(join) => sources.extend(join.sources()),
                FeatureStep::MultiAssetAlign(join) => sources.extend(join.sources()),
                FeatureStep::MarketRegime(classifier) => sources.extend(classifier.sources()),
                FeatureStep::VolumeProfile(profile) => sources.extend(profile.source()),
                _ => {}
            }
        }
        sources.extend(self.trend_guard.iter().flat_map(trend_guard::Guard::sources));
        sources.extend(self.named_features.iter().flat_map(named_features::NamedFeatures::sources));
        sources
    }

    pub(super) fn context_end(&self, key: asof::Source<'_>, final_label: i64) -> i64 {
        let uses_distribution = self.steps.iter().any(|step| matches!(step,
            FeatureStep::VolumeProfile(profile) if profile.source() == Some(key)))
            || self.named_features.iter().flat_map(named_features::NamedFeatures::sources).any(|source| source == key);
        if uses_distribution {
            let width = timeframe_width(self.timeframe).expect("validated primary timeframe");
            let detail = timeframe_width(key.1).expect("validated detail timeframe");
            return final_label.div_euclid(width) * width + width - detail;
        }
        final_label
    }

    pub(super) fn requires_context(&self) -> bool {
        self.trend_guard.as_ref().is_some_and(|guard| guard.sources().next().is_some())
            || self.named_features.iter().flat_map(named_features::NamedFeatures::sources).next().is_some()
            || self.steps.iter().any(|step| matches!(step, FeatureStep::AsOf(_) | FeatureStep::MultiAssetAlign(_))
            || matches!(step, FeatureStep::VolumeProfile(profile) if profile.source().is_some())
            || matches!(step, FeatureStep::MarketRegime(classifier) if classifier.sources().next().is_some()))
    }

    pub(super) fn bind_cash(&mut self, plan: &report::Plan) -> Result<()> {
        let calendar=plan.cash_feature_calendar.as_ref();
        self.features.bind_cash(calendar)?;
        for features in &mut self.additional_features {
            features.bind_cash(calendar)?;
        }
        if let Some(branches) = &mut self.named_features { branches.bind_cash(calendar)?; }
        for step in &mut self.steps {
            match step {
                FeatureStep::Transform {features,..} => features.bind_cash(calendar)?,
                FeatureStep::AsOf(join) => join.bind_cash(calendar)?,
                FeatureStep::MultiAssetAlign(join) => join.bind_cash(calendar)?,
                FeatureStep::MarketRegime(classifier) => classifier.bind_cash(calendar)?,
                FeatureStep::RowMerge(merge) => merge.bind_cash(calendar)?,
                _=>{}
            }
        }
        Ok(())
    }

    pub(super) fn bind_context(&mut self, source: asof::Source<'_>, rows: &Arc<[Bar]>) {
        if let Some(guard) = &mut self.trend_guard { guard.bind_source(source, rows); }
        if let Some(branches) = &mut self.named_features { branches.bind_source(source, rows); }
        for step in &mut self.steps {
            match step {
                FeatureStep::AsOf(join) => join.bind_source(source, rows),
                FeatureStep::MultiAssetAlign(join) => join.bind_source(source, rows),
                FeatureStep::MarketRegime(classifier) => classifier.bind_source(source, rows),
                FeatureStep::VolumeProfile(profile) => profile.bind_source(source, rows),
                _ => {}
            }
        }
    }

    pub(super) fn bind_matching_minutes(&mut self, rows: &Arc<[Bar]>) {
        self.matching_minutes = Some(Arc::clone(rows));
    }

    fn directional_kernels(&mut self) -> Vec<&mut technical::DirectionalMovement> {
        let mut kernels = self.features.directional_kernels().collect::<Vec<_>>();
        if let Some(tracker) = &mut self.tracker { kernels.push(&mut tracker.dmi); }
        for features in &mut self.additional_features {
            kernels.extend(features.directional_kernels());
        }
        if let Some(branches) = &mut self.named_features { kernels.extend(branches.directional_kernels()); }
        for step in &mut self.steps {
            match step {
                FeatureStep::Transform { features, .. } => kernels.extend(features.directional_kernels()),
                FeatureStep::RowMerge(merge) => merge.directional_kernels(&mut kernels),
                _ => {}
            }
        }
        kernels
    }

    fn signal_index(&self, input_index: usize, scored: usize) -> usize {
        match self.steps.last() {
            Some(FeatureStep::Machine { warmup, .. }) if self.stateful => {
                usize::from(scored > 0 || *warmup && input_index > 0)
            }
            _ if self.stateful && self.named_features.as_ref().is_some_and(named_features::NamedFeatures::has_machines) => {
                usize::from(scored > 0 || input_index > 0)
            }
            _ if self.stateful => 0,
            _ => input_index,
        }
    }

    fn features_at(&mut self, bar: Bar, clock: &Clock<'_>, index: usize,
                   feedback: Option<&feedback::Snapshot>, position: Option<lifecycle::PositionSnapshot>,
                   trace: bool) -> Result<(Vec<ScalarValue>, Vec<Value>)> {
        let mut row = self.features.step(bar, clock, index)?;
        let mut transitions = Vec::new();
        let empty_feedback = feedback::Snapshot::default();
        for step in &mut self.steps {
            match step {
                FeatureStep::Machine { machine, observation, warmup } => {
                    if self.stateful && position.is_none() && !*warmup {
                        break;
                    }
                    transitions.extend(machine.step(&mut row, bar, clock, index, position, trace)?);
                    if let Some(observation) = observation {
                        observation.observe(&row, bar.start, position.is_some());
                    }
                }
                FeatureStep::Feedback(merge) => {
                    row = merge.apply(&row, feedback.unwrap_or(&empty_feedback));
                }
                FeatureStep::AsOf(join) => {
                    row = join.step(&row, bar)?;
                }
                FeatureStep::RowMerge(merge) => {
                    row = merge.step(row,bar,clock,index)?;
                }
                FeatureStep::RollingStatistics(statistics) => {
                    statistics.step(&mut row)?;
                }
                FeatureStep::MultiAssetAlign(join) => {
                    if !join.step(&mut row, bar, clock)? { return Ok((Vec::new(), transitions)); }
                }
                FeatureStep::SyntheticSpread(spread) => {
                    if !spread.step(&mut row)? { return Ok((Vec::new(), transitions)); }
                }
                FeatureStep::VolumeProfile(profile) => profile.step(&mut row, bar, clock)?,
                FeatureStep::MarketRegime(classifier) => classifier.step(&mut row, bar, clock.symbol, clock.timeframe)?,
                FeatureStep::Transform { features, warmup } => {
                    if self.stateful && position.is_none() && !*warmup {
                        break;
                    }
                    row = features.compute(bar, row)?;
                }
            }
        }
        if !self.additional_features.is_empty() {
            row.resize(self.anchor_width, ScalarValue::Null);
            for branch in &mut self.additional_features {
                row.extend(branch.step(bar, clock, index)?);
            }
        }
        if let Some(branches) = &mut self.named_features {
            row = branches.append_rows(row, bar, clock, index, trace, &mut transitions)?;
        }
        if let Some(rules) = &self.rules { rules.materialize_groups(&mut row)?; }
        Ok((row, transitions))
    }

    #[cfg(feature = "studio-script")]
    pub(super) fn bind_coded_indicator_metadata(&mut self, metadata: Option<Value>) -> Result<()> {
        let indicator = self.coded_signal.as_mut().filter(|script| script.feature_kind == "feature.indicator_pack");
        match (indicator, metadata) {
            (Some(script), Some(mut metadata)) => {
                if metadata["indicatorConfig"] != *script.feature_config
                    || metadata["nodeId"] != script.feature_node_id
                    || !metadata["computationPlan"].is_object()
                {
                    return Err(invalid("Coded Signal indicator metadata does not match its feature node"));
                }
                script.retained_feature_rows = metadata["replayRetainedRows"].as_u64().unwrap_or_default() as usize;
                script.computation_plan = Some(metadata["computationPlan"].take());
                Ok(())
            }
            (None, None) => Ok(()),
            _ => Err(invalid("Coded Signal indicator metadata is missing or unexpected")),
        }
    }

    #[cfg(feature = "studio-script")]
    fn script_checkpoint(&self, script: &CodedSignal<'_>, latest: Option<&Value>, transitions: &[Value]) -> Option<Value> {
        let (Some(hash), Some(latest), Some(FeatureStep::Machine { machine, .. })) =
            (script.checkpoint_hash.as_deref(), latest, self.steps.last())
        else { return None };
        if machine.retains_window_history() {
            return None;
        }
        let tail = transitions.partition_point(|row| row["barIndex"].as_u64() < latest["barIndex"].as_u64());
        Some(machine.script_checkpoint(latest, hash, &transitions[tail..]))
    }

    pub(super) fn portfolio_signals(
        mut self, bars: &[Bar], start: i64, mut emit: impl FnMut(Bar, usize, &'static str, f64) -> Result<()>,
    ) -> Result<()> {
        #[cfg(feature = "studio-script")]
        if self.coded_signal.is_some() {
            return Err(invalid("shared Studio signal replay does not bind a Coded Signal runtime"));
        }
        if self.stateful || self.volatility_gate.is_some() || self.trend_guard.is_some() {
            return Err(invalid("portfolio signal generation requires a supported vectorized workflow"));
        }
        for movement in self.directional_kernels() {
            movement.initialize(bars);
        }
        let mut history = VecDeque::new();
        let history_capacity = self.history_capacity();
        let mut decision_rows = 0;
        for (index, &bar) in bars.iter().enumerate() {
            let clock = Clock::new(bar, self.symbol, self.timeframe)?;
            let (row, _) = self.features_at(bar, &clock, index, None, None, false)?;
            if bar.start >= start {
                for (occurrence, signal) in self.signals(&row, &clock, bar.close, decision_rows, &history).iter().enumerate() {
                    emit(bar, occurrence, signal.action, signal.entry_price)?;
                }
            }
            decision_rows += usize::from(!row.is_empty());
            self.retain_decision_row(&mut history, history_capacity, bar, row, bar.start < start);
        }
        Ok(())
    }

    pub(super) fn candidate_scan(
        &mut self, bars: &[Bar], start: i64, ledger: &mut lifecycle::Ledger<'_>,
    ) -> Result<(ReplayInput, Vec<Option<f64>>)> {
        #[cfg(feature = "studio-script")]
        if self.coded_signal.is_some() {
            return Err(invalid("historical candidate capture does not bind a Coded Signal runtime"));
        }
        if self.stateful || self.volatility_gate.is_some() || self.trend_guard.is_some() {
            return Err(invalid("model candidate replay requires a supported vectorized workflow"));
        }
        for kernel in self.directional_kernels() {
            kernel.initialize(bars);
        }
        let mut input = ReplayInput::default();
        let mut atr_by_bar = Vec::with_capacity(bars.len());
        let mut history = VecDeque::new();
        let capacity = self.history_capacity();
        let mut decision_rows = 0;
        for (index, &bar) in bars.iter().enumerate() {
            let clock = Clock::new(bar, self.symbol, self.timeframe)?;
            let (row, _) = self.features_at(bar, &clock, index, None, None, false)?;
            let atr = ledger.observe_candidate_atr(bar);
            atr_by_bar.push(atr);
            if bar.start >= start {
                for signal in self.signals(&row, &clock, bar.close, decision_rows, &history) {
                    input.observe(serde_json::to_value(signal)?, bar, atr)?;
                }
            }
            decision_rows += usize::from(!row.is_empty());
            self.retain_decision_row(&mut history, capacity, bar, row, bar.start < start);
        }
        Ok((input, atr_by_bar))
    }

    pub(super) fn candidate_projection(
        &mut self, bars: &[Bar], start: i64, ledger: &mut lifecycle::Ledger<'_>, overlay: Value, request: &Value,
    ) -> Result<Value> {
        let (mut input, _) = self.candidate_scan(bars, start, ledger)?;
        if request["candidateLedgerCapture"]["clockProfile"] == "RTH_1M_TO_5M_V1" {
            let calendar = session::CandidateCalendar::from_request(request, self.symbol)?;
            input.bind_rth_clock(bars, &calendar)?;
        }
        input.project(overlay, self.symbol)
    }

    pub(super) fn source(&self) -> asof::Source<'workflow> {
        (self.symbol, self.timeframe)
    }

    pub(super) fn ledger<'a>(
        &self, workflow: &Value, score_start: i64, task: SignalTraceTask<'a>, execution: Execution,
        risk_enabled: bool, exit_override: Option<&Value>,
    ) -> Result<lifecycle::Ledger<'a>> {
        if !self.lifecycle {
            return Err(invalid("single-clock lifecycle requires the native strategy exit and risk contracts"));
        }
        let run_id = match task {
            SignalTraceTask::Backtest { run_id } => Some(run_id),
            SignalTraceTask::Simulation { input_start } => {
                if input_start.is_some_and(|start| start > score_start) {
                    return Err(invalid("simulation input starts after its scoring window"));
                }
                None
            }
        };
        lifecycle::Ledger::compile(workflow, Some(self.timeframe), score_start, run_id, execution,
            risk_enabled, self.feedback, exit_override)
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn replay_report<'a>(
        mut self, workflow: &Value, bars: impl Iterator<Item = Result<super::historical::Frame>>,
        mut ledger: lifecycle::Ledger<'a>, mut capture: report::Capture<'_>,
        plan: &'a report::Plan, score_start: i64, digest: String, mut projected_signals: Option<&mut super::ml_projection::ProjectedSignals>,
    ) -> Result<ReportInput> {
        let matching_minutes = if plan.minute_matching {
            Some(self.matching_minutes.take().filter(|rows| !rows.is_empty())
                .ok_or_else(|| invalid("minute_matching_bound_1m_source_required"))?)
        } else { None };
        let mut previous_decision_close = None;
        self.bind_cash(plan)?;
        if self.router.is_some() && plan.entry_capacity.is_some() {
            return Err(invalid("routed positions require a single fill-confirmed owner"));
        }
        if self.trend_guard.is_some() && (projected_signals.is_some() || plan.daily_clock_owner.is_some()) {
            return Err(invalid("historical trend guard requires the native intraday workflow clock"));
        }
        if projected_signals.is_some() { ledger.bind_model_projection(); }
        ledger.execution = Some(super::ledger::ReportExecution::new(plan.execution.initial_cash));
        ledger.bind_policy(plan)?;
        let crypto = plan.execution.crypto_market.is_some();
        let mut source = bars.map(|row| row.and_then(|mut frame| {
            if crypto {
                if frame.bar.start.rem_euclid(plan.width) != 0 || frame.bar.end - frame.bar.start != plan.width {
                    return Err(invalid("crypto bar must align to its UTC timeframe grid"));
                }
                frame.bar.source_flags |= super::CRYPTO_UTC;
            }
            Ok(frame)
        })).filter(|row| row.as_ref().map_or(true, |frame| {
            plan.input_start.is_none_or(|lower| frame.bar.start >= lower)
                && plan.research_session.as_ref().is_none_or(|session|frame.bar.start < session.end)
        }));
        let kernels = self.directional_kernels();
        let mut buffered = Vec::new();
        if !kernels.is_empty() && projected_signals.is_none() {
            let mut seeds = kernels.iter().map(|kernel| kernel.seed()).collect::<Vec<_>>();
            for row in source.by_ref() {
                let frame = row?;
                for seed in &mut seeds { seed.observe(frame.bar); }
                buffered.push(frame);
                if seeds.iter().all(technical::DirectionalSeed::ready) { break; }
            }
            for (kernel, seed) in kernels.into_iter().zip(&seeds) { kernel.bind_seed(seed); }
        }
        if let Some(gate) = &mut self.volatility_gate {
            if projected_signals.is_some() || plan.daily_clock_owner.is_some() {
                return Err(invalid("historical volatility range gate requires the native workflow clock"));
            }
            buffered.extend(source.by_ref().collect::<Result<Vec<_>>>()?);
            let scored_start = buffered.partition_point(|frame| frame.bar.start < score_start);
            let mut deltas = buffered[scored_start..].windows(2)
                .map(|pair| pair[1].bar.start - pair[0].bar.start).collect::<Vec<_>>();
            let middle = deltas.len() / 2;
            if !deltas.is_empty() {
                gate.use_interval(*deltas.select_nth_unstable(middle).1);
            }
        }
        #[cfg(feature = "studio-script")]
        let script = self.coded_signal.take();
        #[cfg(feature = "studio-script")]
        if plan.opening_range.is_some() && script.is_some() {
            return Err(invalid("opening_range_protection_requires_native_rule_signals"));
        }
        #[cfg(feature = "studio-script")]
        let mut script_vm = script.as_ref().map(|script| script_vm::ScriptVm::install(script.config)).transpose()?;
        #[cfg(feature = "studio-script")]
        let mut vector_signals = if let Some((script, runtime)) = script.as_ref().zip(script_vm.as_mut()) {
            if projected_signals.is_some() || plan.daily_clock_owner.is_some() {
                return Err(invalid("historical scripted decisions require the native workflow clock"));
            }
            if self.stateful {
                None
            } else {
                buffered.extend(source.by_ref().collect::<Result<Vec<_>>>()?);
                let mut rows = Vec::with_capacity(buffered.len());
                let mut transitions = Vec::new();
                let mut market_rows = Vec::new();
                let simulation = matches!(plan.mode(), SignalTraceTask::Simulation { .. });
                let score_market_only = simulation && script.raw_source();
                for (index, frame) in buffered.iter().enumerate() {
                    let bar = frame.bar;
                    let clock = Clock::new(bar, self.symbol, self.timeframe)?;
                    if script.market_config.is_some() && (!score_market_only || bar.start >= score_start) {
                        market_rows.push(CodedSignal::market_row(bar, &clock)?);
                    }
                    if script.raw_source() { continue; }
                    let (row, observed) = self.features_at(bar, &clock, index, None, None, script.checkpoint_hash.is_some())?;
                    if !row.is_empty() {
                        let output = if script.feature_kind == "feature.indicator_pack" {
                            CodedSignal::indicator_row(&self.names, &row, bar, &clock)?
                        } else { CodedSignal::feature_row(&self.names, &row, bar, &clock)? };
                        rows.push(output);
                        transitions.extend(observed);
                    }
                }
                let mut input = if script.raw_source() {
                    json!({})
                } else {
                    let checkpoint = self.script_checkpoint(script, rows.last(), &transitions);
                    let retained = if simulation { script.retained_feature_rows } else { 0 };
                    script.input(rows, 0, retained, true, transitions, checkpoint)
                };
                if script.market_config.is_some() {
                    input["bars"] = json!(market_rows);
                }
                script.attach_snapshots(&mut input, self.symbol, None);
                let outcome = runtime.rows(input, script.projection, true, None)?;
                let emitted = !outcome.is_empty();
                let mut by_clock: BTreeMap<i64, Vec<Value>> = BTreeMap::new();
                for row in outcome {
                    if let Some(timestamp) = CodedSignal::timestamp(&row) {
                        by_clock.entry(timestamp).or_default().push(row);
                    }
                }
                if emitted && (by_clock.is_empty() || by_clock.last_key_value().is_some_and(|(time, _)| *time >= score_start)
                    && !buffered.iter().any(|frame| frame.bar.start >= score_start && by_clock.contains_key(&frame.bar.start)))
                {
                    return Err(invalid("Backtest workflow signal rows do not match the requested historical bar timestamps."));
                }
                Some(by_clock)
            }
        } else {
            None
        };
        #[cfg(feature = "studio-script")]
        let mut previous_feature = None;
        #[cfg(feature = "studio-script")]
        let mut raw_script_bars = VecDeque::<Value>::new();
        #[cfg(feature = "studio-script")]
        let mut raw_script_initialized = false;
        #[cfg(feature = "studio-script")]
        let raw_script_capacity = script.as_ref().map_or(0, CodedSignal::market_window);
        #[cfg(feature = "studio-script")]
        let mut script_feature_bars = VecDeque::<(Bar, Clock<'_>)>::new();
        let mut bars = buffered.into_iter().map(Ok).chain(source).enumerate().peekable();
        let preserve_source_ordinal = matches!(plan.mode(), SignalTraceTask::Simulation { .. });
        let mut scored = 0;
        let mut decision_rows = 0;
        let mut history = VecDeque::new();
        let history_capacity = self.history_capacity();
        let empty_history = VecDeque::new();
        let needs_position = self.steps.iter().any(|step| matches!(step,
            FeatureStep::Machine { machine, .. } if machine.position_context));
        let projected_requirements = projected_signals.as_ref()
            .and_then(|_| plan.projected_account_requirements());
        let mut exit_preview = lifecycle::ExitPreview::default();
        while let Some((index, source)) = bars.next() {
            let frame = source?;
            ledger.average_volume = frame.average_volume();
            let super::historical::Frame {bar, daily, daily_evidence, chart_fields} = frame;
            let last = bars.peek().is_none();
            if bar.start >= score_start && last && needs_position
                && bar.source_flags & (CLOSED | CLOSED_SNAKE_CASE | CLOSED_PLAIN) == 0
            {
                return Err(invalid("execution_position_closed_bar_required"));
            }
            let clock = Clock::new(bar, self.symbol, self.timeframe)?;
            if bar.start >= score_start && let Some(gate) = &mut self.volatility_gate {
                gate.observe(bar);
            }
            let snapshot = (bar.start >= score_start).then(|| ledger.feedback_snapshot()).flatten();
            let mut open = if let Some(minutes) = &matching_minutes {
                let result = ledger.open_minute_matched_bar(bar, minutes, previous_decision_close)?;
                previous_decision_close = Some(bar.end);
                result
            } else { ledger.open_source_bar(bar, daily)? };
            if let Some(projected) = &mut projected_signals {
                if bar.start >= score_start {
                    let batch = projected.at(bar.start, ledger.current_atr())?;
                    let mut eligible = Vec::new();
                    for signal in batch {
                        let mut event = ledger.projected_risk(bar, &signal, &plan.request)?;
                        let action = signal["action"].as_str().unwrap_or_default();
                        if let Some(requirements) = &projected_requirements && matches!(action, "BUY" | "SELL") {
                            event["accountRuleRequirements"] = requirements.clone();
                        }
                        let mut execution_risk = event.clone();
                        if matches!(action, "BUY" | "SELL") {
                            ledger.update_candidate_daily_risk(bar, &mut execution_risk)?;
                        }
                        eligible.extend(super::ml_projection::executable_signal(signal, &event, &plan.request));
                        projected.risk_events.push(event);
                        projected.execution_risks.push(execution_risk);
                    }
                    exit_preview.observe(&ledger, bar, &eligible, self.symbol, scored)?;
                    let step = ledger.close_projected_bar(bar, open, eligible, self.symbol, last)?;
                    capture.observe_source(bar, bar, scored, step, None, chart_fields)?;
                    scored += 1;
                }
                continue;
            }
            let position = (bar.start >= score_start && self.stateful).then(|| ledger.position_snapshot());
            #[cfg(feature = "studio-script")]
            if let Some((script, runtime)) = script.as_ref().zip(script_vm.as_mut()) {
                let candidates = if let Some(signals) = &mut vector_signals {
                    signals.remove(&bar.start).unwrap_or_default()
                } else if script.market_config.is_some() {
                    if script.shared_market_artifact() {
                        if script_feature_bars.len() == raw_script_capacity { script_feature_bars.pop_front(); }
                        script_feature_bars.push_back((bar, clock.clone()));
                    }
                    let row = CodedSignal::market_row(bar, &clock)?;
                    let mut input = if raw_script_initialized {
                        json!({"bars":[row]})
                    } else {
                        if raw_script_bars.len() == raw_script_capacity { raw_script_bars.pop_front(); }
                        raw_script_bars.push_back(row);
                        if bar.start < score_start { continue; }
                        raw_script_initialized = true;
                        json!({"bars":std::mem::take(&mut raw_script_bars)})
                    };
                    if script.shared_market_artifact() {
                        // Studio runs the indicator on each bounded raw window when
                        // a non-prefix consumer also reads that source. Recursive
                        // indicators must restart at the current window origin.
                        let mut features = Features::compile(script.feature_config, self.width)?;
                        features.bind_cash(plan.cash_feature_calendar.as_ref())?;
                        for movement in features.directional_kernels() {
                            let mut seed = movement.seed();
                            for (bar, _) in &script_feature_bars {
                                seed.observe(*bar);
                                if seed.ready() { break; }
                            }
                            movement.bind_seed(&seed);
                        }
                        let mut rows = Vec::with_capacity(script_feature_bars.len());
                        for (index, (bar, clock)) in script_feature_bars.iter().enumerate() {
                            rows.push(features.step(*bar, clock, index)?);
                        }
                        self.features.computed_rows += features.computed_rows;
                        input["features"] = script.indicator_window(&features.names, rows);
                    }
                    script.attach_snapshots(&mut input, self.symbol, Some(&ledger));
                    let candidates = runtime.rows(input, script.projection, true, Some((raw_script_capacity, bar.start)))?;
                    CodedSignal::at_timestamp(candidates, bar.start)
                } else {
                    let (row, transitions) = self.features_at(bar, &clock, index, snapshot.as_ref(), position,
                        script.checkpoint_hash.is_some() && bar.start >= score_start)?;
                    if row.is_empty() { Vec::new() } else {
                        let mut current = CodedSignal::feature_row(&self.names, &row, bar, &clock)?;
                        let previous = if script.feature_kind == "feature.state_machine" {
                            previous_feature.replace(current.clone())
                        } else {
                            // Stateful Studio calls a direct indicator consumer with
                            // its fresh, projected row and preserves the offset on
                            // the event/open and availability/close timestamps.
                            current["timestamp"] = current["eventTime"].clone();
                            current["end"] = current["availableAt"].clone();
                            None
                        };
                        if bar.start < score_start { continue; }
                        let carry = usize::from(previous.is_some());
                        let checkpoint = self.script_checkpoint(script, Some(&current), &transitions);
                        let rows = previous.into_iter().chain([current]).collect();
                        let mut input = script.input(rows, carry, 0, false, transitions, checkpoint);
                        script.attach_snapshots(&mut input, self.symbol, Some(&ledger));
                        let candidates = runtime.rows(input, script.projection, false, None)?;
                        CodedSignal::at_timestamp(candidates, bar.start)
                    }
                };
                if bar.start >= score_start {
                    capture.observe_backtest_shadow_signals(&candidates)?;
                    let step = ledger.close_coded_bar(bar, open, candidates, self.symbol, last)?;
                    capture.observe_source(bar, bar, scored, step, None, chart_fields)?;
                    scored += 1;
                }
                continue;
            }
            let transition = self.tracker.as_mut().and_then(|tracker| tracker.update(bar, &clock, index));
            let (row, _) = self.features_at(bar, &clock, index, snapshot.as_ref(), position, false)?;
            let signal_index = self.signal_index(if preserve_source_ordinal { index } else { decision_rows }, scored);
            decision_rows += usize::from(!row.is_empty());
            if bar.start < score_start {
                self.retain_decision_row(&mut history, history_capacity, bar, row, true);
                continue;
            }
            if let Some(router) = &mut self.router && !row.is_empty() {
                router.select(&row,&clock,bar,ledger.route_position(),position)?;
            }
            let mut signals = if self.tracker.is_some() { transition.into_iter().collect() }
                else { self.signals(&row, &clock, bar.close, signal_index, &history) };
            if !row.is_empty() && self.flat_gate() && ledger.gate_blocked() {
                // The stateful DSL evaluates the previous carry row together
                // with the current row. The gate records both pre-admission
                // candidates using their local frame indices and ISO labels.
                if let Some((previous, features)) = history.front() {
                    let previous_clock = Clock::new(*previous, self.symbol, self.timeframe)?;
                    let raw = self.signals(features, &previous_clock, previous.close, 0, &empty_history);
                    ledger.record_entry_gate(bar, &mut open, &plan.run_id, raw)?;
                }
                let raw = self.signals(&row, &clock, bar.close, usize::from(!history.is_empty()), &history);
                ledger.record_entry_gate(bar, &mut open, &plan.run_id, raw)?;
                signals.retain(|signal| !matches!(signal.action, "BUY" | "SELL"));
            }
            if let Some(clock) = daily {
                let decision_bar = clock.closing_view(bar);
                let step = ledger.close_source_bar(decision_bar, bar.start, daily, open, signals, last, lifecycle::WorkflowGuards::default())?;
                capture.observe_source(decision_bar, bar, scored, step, daily_evidence, chart_fields)?;
            } else {
                let gate = self.volatility_gate.as_ref().filter(|_| signals.iter().any(|signal| matches!(signal.action, "BUY" | "SELL")))
                    .and_then(|gate| gate.rejection(scored));
                let guards = lifecycle::WorkflowGuards { volatility:gate.as_ref(), trend:self.trend_guard.as_ref() };
                let step = ledger.close_source_bar(bar, bar.start, None, open, signals, last, guards)?;
                capture.observe_source(bar, bar, scored, step, None, chart_fields)?;
            }
            scored += 1;
            self.retain_decision_row(&mut history, history_capacity, bar, row, false);
        }
        if let Some(projected) = projected_signals {
            projected.exit_events = exit_preview.events;
        }
        self.features.emit_computations(&mut capture)?;
        for step in &self.steps {
            match step {
                FeatureStep::Transform { features, .. } => features.emit_computations(&mut capture)?,
                FeatureStep::AsOf(join) => join.emit_computations(&mut capture)?,
                FeatureStep::MultiAssetAlign(join) => join.emit_computations(&mut capture)?,
                FeatureStep::MarketRegime(classifier) => classifier.emit_computations(&mut capture)?,
                FeatureStep::RowMerge(merge) => merge.emit_computations(&mut capture)?,
                _ => {}
            }
        }
        for features in &self.additional_features {
            features.emit_computations(&mut capture)?;
        }
        if let Some(branches) = &self.named_features { branches.emit_computations(&mut capture)?; }
        if self.stateful {
            let mut observed = 0;
            let mut truncated = false;
            for step in &self.steps {
                if let FeatureStep::Machine { observation: Some(observation), .. } = step {
                    if observed == 64 {
                        truncated = true;
                        break;
                    }
                    if observation.emit(&mut capture)? {
                        observed += 1;
                        truncated |= observation.truncated();
                    }
                }
            }
            if let Some(router) = &self.router {
                router.emit_observations(&mut capture,&mut observed,&mut truncated)?;
            }
            capture.feature_observation(None, serde_json::json!({
                "observation":"coverage", "truncated":truncated, "observedNodeCount":observed,
            }))?;
        }
        capture.open_entries = ledger.open_entries();
        let execution = ledger.execution.ok_or_else(|| invalid("missing Studio execution facts"))?;
        capture.finish(execution, workflow.clone(), digest)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v3_session_vwap() -> Value {
        json!({"version":"indicator_pack.v3", "computations":[{
            "id":"session_vwap", "kind":"indicator",
            "implementation":{"name":"session_vwap", "version":"1.0.0"},
            "inputs":{"source":{"ref":"bar.hlc3", "type":"series"},
                      "volume":{"ref":"bar.volume", "type":"series"}},
            "parameters":{"resetTime":"18:00:00", "sessionTimezone":"America/New_York"},
            "outputs":{"value":"vwapValue"}, "condition":{"type":"always"}
        }]})
    }

    #[test]
    fn v3_session_vwap_matches_v2_on_closed_bars_across_evening_reset() {
        for (source, offset) in [("hlc3", 0.0), ("close", 1.0)] {
            let mut config = v3_session_vwap();
            let computation = &mut config["computations"][0];
            computation["inputs"]["source"]["ref"] = json!(format!("bar.{source}"));
            let legacy = json!({"version":"indicator_pack.v2", "features":[{
                "type":"session_vwap", "inputs":{"source":source}, "outputs":["vwapValue"],
                "params":computation["parameters"]
            }]});
            let mut v2 = Features::compile(&legacy, 300).unwrap();
            let mut v3 = Features::compile(&config, 300).unwrap();
            assert_eq!(v3.names.last().unwrap(), "vwapValue");
            let rows = [
                ("2025-03-07T22:55:00Z", 100.0, 10.0, Some(100.0)),
                ("2025-03-07T23:00:00Z", 110.0, 0.0, None),
                ("2025-03-07T23:05:00Z", 120.0, 10.0, Some(120.0)),
                ("2025-03-07T23:10:00Z", 140.0, 30.0, Some(135.0)),
                ("2025-03-10T21:55:00Z", 150.0, 5.0, Some(150.0)),
                ("2025-03-10T22:00:00Z", 160.0, 5.0, Some(160.0)),
            ];
            for (index, (timestamp, price, volume, expected)) in rows.into_iter().enumerate() {
                let start = DateTime::parse_from_rfc3339(timestamp).unwrap().timestamp();
                let bar = Bar { start, end: start + 300, open: price, high: price + 4.0,
                    low: price - 5.0, close: price + 1.0, ny_close_second: 0, volume, source_flags: 0 };
                let clock = Clock::new(bar, "MNQ", "5m").unwrap();
                let value = numeric(&v3.step(bar, &clock, index).unwrap()[RAW_FIELDS.len()]);
                assert_eq!(value, expected.map(|price| price + offset));
                assert_eq!(value, numeric(&v2.step(bar, &clock, index).unwrap()[RAW_FIELDS.len()]));
            }
        }
    }

    #[test]
    fn v3_session_vwap_refuses_unbound_sources_and_invalid_parameters() {
        for (path, value) in [
            ("/inputs/source/ref", json!("bar.open")),
            ("/inputs/source/ref", json!("feature.close")),
            ("/inputs/source/type", json!("constant")),
            ("/inputs/volume/ref", json!("bar.close")),
            ("/inputs/volume/type", json!("constant")),
            ("/parameters/resetTime", json!("18:00")),
            ("/parameters/sessionTimezone", json!("Not/AZone")),
            ("/outputs/value", json!("close")),
        ] {
            let mut config = v3_session_vwap();
            *config["computations"][0].pointer_mut(path).unwrap() = value;
            assert!(Features::compile(&config, 300).is_err(), "{path}");
        }
        let mut config = v3_session_vwap();
        config["computations"][0]["inputs"].as_object_mut().unwrap().remove("volume");
        assert!(Features::compile(&config, 300).is_err());
        let mut config = v3_session_vwap();
        config["computations"][0]["parameters"]["offset"] = json!(1);
        assert!(Features::compile(&config, 300).is_err());
        let mut config = v3_session_vwap();
        config["version"] = json!("computation_transform.v1");
        assert!(Features::compile_computations(&config, 300, vec![], true).is_err());
    }

    #[test]
    fn v2_session_vwap_uses_hlc3_and_resets_at_local_open() {
        let config = json!({
            "version": "indicator_pack.v2",
            "features": [{"type": "session_vwap", "inputs": {"source": "hlc3"},
                "outputs": ["sessionVwap"], "params": {"resetTime": "09:30:00",
                    "sessionTimezone": "America/New_York"}}],
            "derivedFeatures": {"vwapDisplacement": "close - sessionVwap"},
        });
        let mut features = Features::compile(&config, 300).unwrap();
        let rows = [
            ("2025-03-07T14:25:00Z", 100.0, 10.0, Some(100.0)),
            ("2025-03-07T14:30:00Z", 110.0, 0.0, None),
            ("2025-03-07T14:35:00Z", 120.0, 10.0, Some(120.0)),
            ("2025-03-07T14:40:00Z", 140.0, 30.0, Some(135.0)),
            // The same New York opening is an hour earlier in UTC after DST.
            ("2025-03-10T13:30:00Z", 150.0, 5.0, Some(150.0)),
            ("2025-03-10T13:35:00Z", 180.0, 0.0, Some(150.0)),
        ];
        for (index, (timestamp, price, volume, expected)) in rows.into_iter().enumerate() {
            let start = DateTime::parse_from_rfc3339(timestamp).unwrap().timestamp();
            let bar = Bar { start, end: start + 300, open: price, high: price + 4.0,
                low: price - 5.0, close: price + 1.0, ny_close_second: 0, volume, source_flags: 0 };
            let clock = Clock::new(bar, "QQQ", "5m").unwrap();
            let row = features.step(bar, &clock, index).unwrap();
            assert_eq!(numeric(&row[RAW_FIELDS.len()]), expected);
            assert_eq!(numeric(&row[RAW_FIELDS.len() + 1]), expected.map(|vwap| bar.close - vwap));
        }
    }
}
