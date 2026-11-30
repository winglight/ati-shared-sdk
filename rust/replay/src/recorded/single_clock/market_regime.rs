//! Finite-window two-axis market regime classification.

use std::{collections::VecDeque, sync::Arc};

use chrono::{DateTime, SecondsFormat};
use serde_json::Value;

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{Bar, Clock, Features, ScalarValue, asof::{Source, source_identity}, technical::precise_sum, timeframe_width};

const DIRECTION_WEIGHT: [(&str, f64); 4] = [
    ("efficiencyRatio", 0.35), ("adx", 0.25), ("slope", 0.25), ("regressionR2", 0.15),
];
const VOLATILITY_WEIGHT: [(&str, f64); 3] = [
    ("atrPercentile", 0.50), ("realizedVolatilityPercentile", 0.30), ("bandwidthPercentile", 0.20),
];

pub(super) const COLUMNS: [&str; 12] = [
    "end", "marketRegime", "trendDirection", "directionalityState", "directionalityScore",
    "volatilityState", "volatilityScore", "marketRegimeConfidence", "previousMarketRegime", "regimeChanged",
    "regimeBarsHeld", "regimeReasonCodes",
];

type Weights = Vec<(String, f64)>;

fn number(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str()?.trim().parse().ok()).filter(|value| value.is_finite())
}

fn count(value: &Value, default: usize, minimum: usize) -> Result<usize> {
    let size = if value.is_null() { default } else {
        number(value).filter(|value| *value >= 1.0 && *value < usize::MAX as f64)
            .ok_or_else(|| invalid("market_regime_config_invalid"))? as usize
    };
    (size >= minimum).then_some(size).ok_or_else(|| invalid("market_regime_config_invalid"))
}

fn threshold(value: &Value, default: f64) -> Result<f64> {
    let threshold = if value.is_null() { Some(default) } else { number(value) };
    threshold.filter(|value| (0.0..=1.0).contains(value)).ok_or_else(|| invalid("market_regime_threshold_invalid"))
}

fn weights(value: &Value, default: &[(&str, f64)]) -> Result<Weights> {
    let mut weights = if let Some(values) = value.as_object() {
        values.iter().map(|(name, value)| {
            let weight = number(value).filter(|value| *value >= 0.0).ok_or_else(|| invalid("market_regime_weight_invalid"))?;
            Ok((name.clone(), weight))
        }).collect::<Result<Weights>>()?
    } else {
        default.iter().map(|&(name, value)| (name.to_owned(), value)).collect()
    };
    let sum = weights.iter().map(|(_, weight)| weight).sum::<f64>();
    if !sum.is_finite() || sum <= 0.0 {
        return Err(invalid("market_regime_weight_invalid"));
    }
    for (_, weight) in &mut weights { *weight /= sum; }
    Ok(weights)
}

struct Config {
    efficiency: usize,
    adx: usize,
    smoothing: usize,
    regression: usize,
    atr: usize,
    realized: usize,
    bandwidth: usize,
    percentile: usize,
    direction_weight: Weights,
    volatility_weight: Weights,
    source_weights: Weights,
    trend: (f64, f64),
    volatility: (f64, f64),
    confirm: usize,
    hold: usize,
    retain_uncertain: bool,
}

impl Config {
    fn compile(config: &Value) -> Result<Self> {
        if config["version"] != "market_regime.two_axis.v1" {
            return Err(invalid("market_regime_version_unsupported"));
        }
        let direction = &config["directionality"];
        let volatility = &config["volatility"];
        let thresholds = &config["thresholds"];
        let transition = &config["transition"];
        let trend = (threshold(&thresholds["trendEnter"], 0.65)?, threshold(&thresholds["trendExit"], 0.50)?);
        let vol = (threshold(&thresholds["highVolEnter"], 0.70)?, threshold(&thresholds["highVolExit"], 0.55)?);
        if trend.0 <= trend.1 || vol.0 <= vol.1 {
            return Err(invalid("market_regime_threshold_invalid"));
        }
        let retain_uncertain = match transition["uncertainPolicy"].as_str().unwrap_or("retain_previous").trim() {
            "retain_previous" => true,
            "unknown" => false,
            _ => return Err(invalid("market_regime_transition_invalid")),
        };
        Ok(Self {
            efficiency: count(&direction["efficiencyLookback"], 20, 1)?,
            adx: count(&direction["adxLength"], 14, 1)?,
            smoothing: count(&direction["adxSmoothing"], 14, 1)?,
            regression: count(&direction["regressionLookback"], 30, 2)?,
            atr: count(&volatility["atrLength"], 14, 1)?,
            realized: count(&volatility["realizedVolatilityLookback"], 20, 2)?,
            bandwidth: count(&volatility["bandwidthLookback"], 20, 2)?,
            percentile: count(&volatility["percentileLookback"], 200, 2)?,
            direction_weight: weights(&direction["weights"], &DIRECTION_WEIGHT)?,
            volatility_weight: weights(&volatility["weights"], &VOLATILITY_WEIGHT)?,
            source_weights: weights(&config["sourceWeights"], &[("primary", 1.0)])?,
            trend, volatility: vol,
            confirm: count(&transition["confirmBars"], 3, 1)?,
            hold: count(&transition["minimumHoldBars"], 5, 1)?,
            retain_uncertain,
        })
    }

    fn source_weight(&self, alias: &str, frame: &str) -> f64 {
        [alias, frame, "context"].iter().find_map(|field| self.source_weights.iter()
            .find_map(|(name, value)| (name == field).then_some(*value))).unwrap_or(1.0)
    }
}

fn retain<T>(window: &mut VecDeque<T>, value: T, size: usize) {
    if window.len() >= size { window.pop_front(); }
    window.push_back(value);
}

fn tail<T>(window: &VecDeque<T>, size: usize) -> impl Iterator<Item = &T> + Clone {
    window.iter().skip(window.len().saturating_sub(size))
}

fn deviation(values: impl Iterator<Item = f64> + Clone, size: usize, partials: &mut Vec<f64>) -> f64 {
    let mean = precise_sum(values.clone(), partials) / size as f64;
    (precise_sum(values.map(|value| (value - mean).powi(2)), partials) / size as f64).sqrt()
}

fn rank(window: &mut VecDeque<Option<f64>>, value: Option<f64>, period: usize) -> Option<f64> {
    retain(window, value, period);
    let value = value?;
    if window.len() < period { return None; }
    let (mut below, mut equal) = (0, 0);
    for candidate in window {
        let candidate = (*candidate)?;
        below += usize::from(candidate < value);
        equal += usize::from(candidate == value);
    }
    Some((below as f64 + equal as f64 * 0.5) / period as f64)
}

fn weighted<const N: usize>(inputs: [Option<f64>; N], names: [(&str, f64); N], weights: &Weights) -> Option<f64> {
    let mut score = 0.0;
    for (field, weight) in weights.iter().filter(|(_, weight)| *weight > 0.0) {
        let slot = names.iter().position(|(name, _)| name == field)?;
        score += inputs[slot]? * weight;
    }
    Some(score.clamp(0.0, 1.0))
}

#[derive(Clone, Default)]
struct Metrics {
    direction: Option<f64>,
    volatility: Option<f64>,
    signed_slope: Option<f64>,
}

#[derive(Default)]
struct MarketMetrics {
    previous: Option<Bar>,
    prices: VecDeque<f64>,
    moves: VecDeque<(f64, f64, f64)>,
    true_range: VecDeque<f64>,
    dx: VecDeque<f64>,
    returns: VecDeque<Option<f64>>,
    atr_history: VecDeque<Option<f64>>,
    realized_history: VecDeque<Option<f64>>,
    bandwidth_history: VecDeque<Option<f64>>,
    partials: Vec<f64>,
}

impl MarketMetrics {
    fn step(&mut self, config: &Config, bar: Bar) -> Metrics {
        let history = config.efficiency.saturating_add(1).max(config.regression).max(config.bandwidth);
        retain(&mut self.prices, bar.close, history);
        let tr = if let Some(previous) = self.previous.replace(bar) {
            let tr = (bar.high - bar.low).max((bar.high - previous.close).abs()).max((bar.low - previous.close).abs());
            let up = bar.high - previous.high;
            let down = previous.low - bar.low;
            let plus = if up > down && up > 0.0 { up } else { 0.0 };
            let minus = if down > up && down > 0.0 { down } else { 0.0 };
            retain(&mut self.moves, (tr, plus, minus), config.adx);
            if self.moves.len() == config.adx {
                let range = self.moves.iter().map(|point| point.0).sum::<f64>();
                let plus = 100.0 * self.moves.iter().map(|point| point.1).sum::<f64>() / range;
                let minus = 100.0 * self.moves.iter().map(|point| point.2).sum::<f64>() / range;
                let dx = if range <= 0.0 || plus + minus <= 0.0 { 0.0 }
                    else { 100.0 * (plus - minus).abs() / (plus + minus) };
                retain(&mut self.dx, dx, config.smoothing);
            }
            let result = (previous.close > 0.0 && bar.close > 0.0).then(|| (bar.close / previous.close).ln());
            retain(&mut self.returns, result, config.realized);
            tr
        } else { bar.high - bar.low };
        retain(&mut self.true_range, tr, config.atr);
        let atr = (self.true_range.len() == config.atr)
            .then(|| precise_sum(self.true_range.iter().copied(), &mut self.partials) / config.atr as f64);
        let adx = (self.dx.len() == config.smoothing)
            .then(|| (precise_sum(self.dx.iter().copied(), &mut self.partials) / config.smoothing as f64 / 50.0).clamp(0.0, 1.0));
        let efficiency = if self.prices.len() > config.efficiency {
            let window = tail(&self.prices, config.efficiency + 1);
            let movement = (bar.close - *window.clone().next().unwrap()).abs();
            let path = window.clone().zip(window.skip(1)).map(|(left, right)| (right - left).abs()).sum::<f64>();
            Some(if path <= 0.0 { 0.0 } else { (movement / path).clamp(0.0, 1.0) })
        } else { None };
        let (slope, regression) = if self.prices.len() >= config.regression {
            let n = config.regression as f64;
            let mean_x = (n - 1.0) / 2.0;
            let denominator = (0..config.regression).map(|index| (index as f64 - mean_x).powi(2)).sum::<f64>();
            let range = tail(&self.prices, config.regression);
            let mean_y = precise_sum(range.clone().copied(), &mut self.partials) / n;
            let slope = range.clone().enumerate().map(|(i, y)| (i as f64 - mean_x) * (y - mean_y)).sum::<f64>() / denominator;
            let total = range.clone().map(|y| (y - mean_y).powi(2)).sum::<f64>();
            let residual = range.enumerate().map(|(i, y)| (y - (mean_y + slope * (i as f64 - mean_x))).powi(2)).sum::<f64>();
            (Some(slope), Some(if total <= 0.0 { 1.0 } else { (1.0 - residual / total).clamp(0.0, 1.0) }))
        } else { (None, None) };
        let signed_slope = slope.zip(atr).filter(|(_, atr)| *atr > 0.0)
            .map(|(slope, atr)| (slope * config.regression as f64 / (atr * 3.0)).clamp(-1.0, 1.0));
        let atr_relative = atr.filter(|_| bar.close != 0.0).map(|atr| (atr / bar.close).abs());
        let realized = (self.returns.len() == config.realized && self.returns.iter().all(Option::is_some))
            .then(|| deviation(self.returns.iter().flatten().copied(), config.realized, &mut self.partials));
        let bandwidth = if self.prices.len() >= config.bandwidth {
            let window = tail(&self.prices, config.bandwidth).copied();
            let mean = precise_sum(window.clone(), &mut self.partials) / config.bandwidth as f64;
            (mean != 0.0).then(|| 4.0 * deviation(window, config.bandwidth, &mut self.partials) / mean.abs())
        } else { None };
        Metrics {
            direction: weighted([efficiency, adx, signed_slope.map(f64::abs), regression], DIRECTION_WEIGHT, &config.direction_weight),
            volatility: weighted([
                rank(&mut self.atr_history, atr_relative, config.percentile),
                rank(&mut self.realized_history, realized, config.percentile),
                rank(&mut self.bandwidth_history, bandwidth, config.percentile),
            ], VOLATILITY_WEIGHT, &config.volatility_weight),
            signed_slope,
        }
    }
}

#[derive(Clone, Copy, Default, PartialEq)]
enum Axis {
    #[default]
    Unknown,
    Low,
    High,
}

impl Axis {
    fn observe(self, score: Option<f64>, (enter, exit): (f64, f64)) -> Self {
        let Some(score) = score else { return Self::Unknown };
        match self {
            Self::High => if score <= exit { Self::Low } else { Self::High },
            Self::Low => if score >= enter { Self::High } else { Self::Low },
            Self::Unknown if score >= enter => Self::High,
            Self::Unknown if score <= exit => Self::Low,
            Self::Unknown => Self::Unknown,
        }
    }
}

fn regime(direction: Axis, volatility: Axis) -> &'static str {
    match (direction, volatility) {
        (Axis::Low, Axis::Low) => "RANGE_LOW_VOL",
        (Axis::High, Axis::Low) => "TREND_LOW_VOL",
        (Axis::Low, Axis::High) => "RANGE_HIGH_VOL",
        (Axis::High, Axis::High) => "TREND_HIGH_VOL",
        _ => "UNKNOWN",
    }
}

struct Context<'a> {
    source: Source<'a>,
    weight: f64,
    bars: Arc<[Bar]>,
    position: usize,
    metrics: MarketMetrics,
    current: Option<Metrics>,
    features: Option<Features>,
}

pub(super) struct Classifier<'a> {
    config: Config,
    primary: MarketMetrics,
    context: Vec<Context<'a>>,
    direction: Axis,
    volatility: Axis,
    current: &'static str,
    pending: Option<&'static str>,
    confirmation: usize,
    held: usize,
}

fn source<'a>(graph: &WorkflowGraph<'a>, id: &'a str) -> Result<Source<'a>> {
    if graph.node_type(id) != "source.market_bars" || graph.node(id)["enabled"] != true
        || !graph.incoming(id).is_empty()
    {
        return Err(invalid("market regime context requires independent native market bars"));
    }
    source_identity(&graph.node(id)["config"])
}

impl<'a> Classifier<'a> {
    pub(super) fn compile(
        graph: &WorkflowGraph<'a>, id: &'a str,
    ) -> Result<(&'a str, Self, Vec<&'a str>)> {
        let config = Config::compile(&graph.node(id)["config"])?;
        let primary = graph.single_input(id, "primary")?;
        let mut context = Vec::new();
        let mut nodes = Vec::new();
        let mut aliases = std::collections::BTreeSet::new();
        for edge in graph.incoming(id) {
            if !matches!(edge["fromPath"].as_str(), Some("$" | "$.data.bars")) || !edge["when"].is_null()
                || !edge["toInputHandle"].is_null()
            {
                return Err(invalid("unsupported historical market regime edge"));
            }
            let node = edge["fromNodeId"].as_str().expect("validated historical workflow");
            match edge["toInputKey"].as_str() {
                Some("primary") if edge["toInputAlias"].is_null() => continue,
                Some("contextFeatures") => {}
                _ => return Err(invalid("unsupported historical market regime port")),
            }
            let fallback = format!("context_{}", context.len());
            let alias = edge["toInputAlias"].as_str().unwrap_or(&fallback);
            if !aliases.insert(alias.to_owned()) {
                return Err(invalid("market_regime_context_alias_invalid"));
            }
            let (identity, features) = if graph.node_type(node) == "feature.indicator_pack" && graph.node(node)["enabled"] == true {
                graph.sole_edge(node, "bars", "$.data.bars")?;
                let market = graph.single_input(node, "bars")?;
                let identity = source(graph, market)?;
                let features = Features::compile(&graph.node(node)["config"], timeframe_width(identity.1).unwrap())?.for_node(node);
                nodes.push(market);
                (identity, Some(features))
            } else {
                (source(graph, node)?, None)
            };
            context.push(Context {
                source: identity, weight: config.source_weight(alias, identity.1),
                bars: Arc::from([]), position: 0, metrics: MarketMetrics::default(), current: None, features,
            });
            nodes.push(node);
        }
        if context.len() > 4 { return Err(invalid("market_regime_context_limit")); }
        Ok((primary, Self {
            config, primary: MarketMetrics::default(), context, direction: Axis::Unknown, volatility: Axis::Unknown,
            current: "UNKNOWN", pending: None, confirmation: 0, held: 0,
        }, nodes))
    }

    pub(super) fn sources(&self) -> impl Iterator<Item = Source<'a>> + '_ {
        self.context.iter().map(|item| item.source)
    }

    pub(super) fn bind_source(&mut self, source: Source<'_>, bars: &Arc<[Bar]>) {
        for context in self.context.iter_mut().filter(|context| context.source == source) {
            if let Some(features) = &mut context.features {
                features.initialize_indicators(bars);
            }
            context.bars = Arc::clone(bars);
        }
    }

    pub(super) fn bind_cash(&mut self, calendar: Option<&super::cash_features::Calendar>) -> Result<()> {
        for features in self.context.iter_mut().filter_map(|context| context.features.as_mut()) {
            features.bind_cash(calendar)?;
        }
        Ok(())
    }

    pub(super) fn emit_computations(&self, capture: &mut super::report::Capture<'_>) -> Result<()> {
        for features in self.context.iter().filter_map(|context| context.features.as_ref()) {
            features.emit_computations(capture)?;
        }
        Ok(())
    }

    fn scores(&mut self, bar: Bar, symbol: &str, timeframe: &str) -> Result<Metrics> {
        let primary = self.primary.step(&self.config, bar);
        for context in &mut self.context {
            if context.source.0 != symbol || context.bars.is_empty() {
                return Err(invalid("market_regime_context_symbol_or_source_invalid"));
            }
            while let Some(&candidate) = context.bars.get(context.position) {
                if candidate.end > bar.end { break; }
                if let Some(features) = &mut context.features {
                    let clock = Clock::new(candidate, context.source.0, context.source.1)?;
                    features.step(candidate, &clock, context.position)?;
                }
                context.current = Some(context.metrics.step(&self.config, candidate));
                context.position += 1;
            }
        }
        if self.context.iter().any(|context| context.current.is_none()) {
            return Ok(Metrics::default());
        }
        let primary_weight = self.config.source_weight("primary", timeframe);
        let values = std::iter::once((&primary, primary_weight)).chain(self.context.iter()
            .map(|context| (context.current.as_ref().expect("matched context"), context.weight)));
        let score = |value: fn(&Metrics) -> Option<f64>, minimum: f64| {
            let (mut sum, mut total) = (0.0, 0.0);
            for (metric, weight) in values.clone().filter(|(_, weight)| *weight > 0.0) {
                if let Some(value) = value(metric) {
                    sum += value * weight;
                    total += weight;
                }
            }
            (total > 0.0).then(|| (sum / total).clamp(minimum, 1.0))
        };
        Ok(Metrics {
            direction: score(|metrics| metrics.direction, 0.0),
            volatility: score(|metrics| metrics.volatility, 0.0),
            signed_slope: score(|metrics| metrics.signed_slope, -1.0),
        })
    }

    pub(super) fn step(&mut self, row: &mut Vec<ScalarValue>, bar: Bar, symbol: &str, timeframe: &str) -> Result<()> {
        let scores = self.scores(bar, symbol, timeframe)?;
        let direction = self.direction.observe(scores.direction, self.config.trend);
        let volatility = self.volatility.observe(scores.volatility, self.config.volatility);
        let previous = self.current;
        let mut candidate = regime(direction, volatility);
        if candidate == "UNKNOWN" && self.config.retain_uncertain {
            candidate = previous;
        }
        if candidate != "UNKNOWN" && candidate != previous {
            self.confirmation = if self.pending == Some(candidate) { self.confirmation + 1 } else { 1 };
            self.pending = Some(candidate);
            if self.confirmation >= self.config.confirm && (previous == "UNKNOWN" || self.held >= self.config.hold) {
                self.current = candidate;
                self.pending = None;
                self.confirmation = 0;
                self.held = 1;
                self.direction = direction;
                self.volatility = volatility;
            } else if previous != "UNKNOWN" {
                self.held += 1;
            }
        } else {
            self.pending = None;
            self.confirmation = 0;
            if candidate != "UNKNOWN" {
                self.direction = direction;
                self.volatility = volatility;
            }
            if previous != "UNKNOWN" { self.held += 1; }
        }
        let trend = match (self.current, scores.signed_slope) {
            ("UNKNOWN", _) => "UNKNOWN",
            (regime, Some(slope)) if regime.starts_with("TREND") && slope > 0.05 => "UP",
            (regime, Some(slope)) if regime.starts_with("TREND") && slope < -0.05 => "DOWN",
            _ => "NONE",
        };
        let (confidence, mut reasons) = if let (Some(direction), Some(volatility)) = (scores.direction, scores.volatility) {
            let confidence = (direction - 0.5).abs().min((volatility - 0.5).abs()) * 2.0;
            let direction = if direction >= self.config.trend.0 { "DIRECTIONALITY_ABOVE_TREND_ENTER" }
                else { "DIRECTIONALITY_BELOW_TREND_ENTER" };
            let volatility = if volatility >= self.config.volatility.0 { "VOLATILITY_ABOVE_HIGH_ENTER" }
                else { "VOLATILITY_BELOW_HIGH_ENTER" };
            (confidence, vec![direction, volatility])
        } else {
            (0.0, vec!["INSUFFICIENT_WARMUP_OR_CONTEXT"])
        };
        if reasons.len() == 2 && let Some(slope) = scores.signed_slope {
            reasons.push(if slope > 0.0 { "POSITIVE_SLOPE" } else if slope < 0.0 { "NEGATIVE_SLOPE" } else { "FLAT_SLOPE" });
        }
        let end = DateTime::from_timestamp(bar.end, 0).ok_or_else(|| invalid("market_regime_end_invalid"))?
            .to_rfc3339_opts(SecondsFormat::Secs, false);
        let text = |value: &str| ScalarValue::Text(value.to_owned());
        row.truncate(super::RAW_FIELDS.len());
        row.extend([
            ScalarValue::Text(end), text(self.current), text(trend),
            text(match self.direction { Axis::High => "TREND", Axis::Low => "RANGE", Axis::Unknown => "UNKNOWN" }),
            scores.direction.map_or(ScalarValue::Null, ScalarValue::Number),
            text(match self.volatility { Axis::High => "HIGH", Axis::Low => "LOW", Axis::Unknown => "UNKNOWN" }),
            scores.volatility.map_or(ScalarValue::Null, ScalarValue::Number), ScalarValue::Number(confidence),
            text(previous), ScalarValue::Bool(self.current != previous), ScalarValue::Integer(self.held as i64),
            ScalarValue::TextList(reasons.into_iter().map(str::to_owned).collect()),
        ]);
        Ok(())
    }
}
