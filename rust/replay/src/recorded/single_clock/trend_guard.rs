//! Legacy historical trend protection on independently closed context bars.

use serde_json::{Value, json};

use crate::{Result, invalid};

use super::{asof::{self, Source}, technical::HullMean, timeframe_width};
use super::super::{Bar, studio::metrics::round};

const WEIGHTS: [(&str, f64); 6] = [
    ("trend_alignment", 0.30),
    ("regime_quality", 0.20),
    ("entry_location", 0.20),
    ("execution_safety", 0.15),
    ("time_window", 0.10),
    ("market_context", 0.05),
];

struct Trend<'a> {
    source: Option<Source<'a>>,
    period: u32,
    points: Vec<(i64, Option<&'static str>)>,
}

pub(super) struct Guard<'a> {
    require_alignment: bool,
    higher_alignment: bool,
    block_misalignment: bool,
    block_missing: bool,
    trends: Vec<Trend<'a>>,
    min_adx: f64,
    blocked_windows: Vec<(i64, i64)>,
    allowed_windows: Vec<(i64, i64)>,
    has_allowed_windows: bool,
    weights: [f64; 6],
    allow_threshold: f64,
    degrade_threshold: f64,
    position_multiplier: f64,
    require_limit_order: bool,
    slippage: f64,
    ttl: f64,
}

fn numeric(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str().and_then(|value| value.trim().parse().ok()))
        .filter(|number| number.is_finite())
}

fn boolean(value: &Value, default: bool) -> bool {
    match value.as_str().map(|value| value.trim().to_ascii_lowercase()).as_deref() {
        Some("true" | "1" | "yes" | "on") => true,
        Some("false" | "0" | "no" | "off") => false,
        _ => value.as_bool().unwrap_or(default),
    }
}

fn minute(value: &str) -> Option<i64> {
    let (hour, minute) = value.trim().split_once(':')?;
    let hour: i64 = hour.trim().parse().ok()?;
    let minute: i64 = minute.trim().parse().ok()?;
    ((0..24).contains(&hour) && (0..60).contains(&minute)).then_some(hour * 60 + minute)
}

fn windows(value: Option<&Value>) -> Vec<(i64, i64)> {
    value.and_then(Value::as_array).into_iter().flatten().filter_map(|item| {
        let (start, end) = item.as_str()?.trim().split_once('-')?;
        Some((minute(start)?, minute(end)?))
    }).collect()
}

fn inside(now: i64, (start, end): (i64, i64)) -> bool {
    if start <= end { (start..=end).contains(&now) } else { now >= start || now <= end }
}

impl<'a> Guard<'a> {
    pub(super) fn compile(workflow: &'a Value, config: &'a Value, primary: Source<'a>) -> Result<Self> {
        let require_alignment = boolean(&config["requireMtfAlignment"], true);
        let higher_alignment = if let Some(regime) = config.get("marketRegimeFilter") {
            if !regime.is_object() || regime.get("enabled").is_some_and(|value| !value.is_boolean()) {
                return Err(invalid("invalid trend guard market regime switch"));
            }
            regime["enabled"].as_bool().unwrap_or(true)
        } else { true };
        let nodes = workflow["nodes"].as_array().ok_or_else(|| invalid("missing historical trend guard workflow nodes"))?;
        let eligible_sources = nodes.iter().filter(|node| node["type"] == "source.market_bars" && node["enabled"] == true)
            .map(|node| asof::source_identity(&node["config"])).collect::<Result<Vec<_>>>()?;
        let mtf = &config["mtfAlignment"];
        let mut frames = Vec::new();
        if require_alignment && higher_alignment {
            if let Some(required) = mtf["requiredTimeframes"].as_array() {
                for frame in required.iter().filter_map(Value::as_str).map(str::trim).filter(|frame|!frame.is_empty()) {
                    if !frames.contains(&frame) { frames.push(frame); }
                }
            }
            if frames.is_empty() {
                for &(_, frame) in &eligible_sources {
                    if frame != primary.1 && !frames.contains(&frame) { frames.push(frame); }
                }
            }
        }
        let mut trends = Vec::new();
        for frame in frames {
            if timeframe_width(frame).is_none() {
                return Err(invalid("historical trend guard requires an independent intraday source"));
            }
            let referenced = mtf["trendFeatureRefs"].as_array().into_iter().flatten().filter(|value|value["timeframe"] == frame)
                .filter_map(|reference| nodes.iter().find(|node| node["nodeId"] == reference["nodeId"])).last();
            let pack = referenced.or_else(||nodes.iter().find(|node|
                node["type"] == "feature.indicator_pack" && node["config"]["timeframe"] == frame));
            let period = pack.and_then(|node| numeric(&node["config"]["hmaLen"])).filter(|length|*length >= 1.0)
                .unwrap_or(55.0) as u32;
            if period > 65_536 { return Err(invalid("historical trend guard HMA period exceeds limit")); }
            let source = if frame == primary.1 { Some(primary) } else {
                eligible_sources.iter().copied().find(|source| source.1 == frame)
            };
            trends.push(Trend { source, period, points: Vec::new() });
        }
        let value = |name: &str, default| numeric(&config[name]).filter(|number|*number != 0.0).unwrap_or(default);
        let window_config = |current, old| {
            config.get(current).filter(|value|value.as_array().is_some_and(|array|!array.is_empty()))
                .or_else(||config.get(old))
        };
        let allowed = window_config("allowedWindows", "allowed_windows");
        Ok(Self { require_alignment, higher_alignment,
            block_misalignment: boolean(&config["blockOnMtfMisalignment"], true),
            block_missing: boolean(&config["blockOnMissingHtf"], false),
            trends, min_adx: numeric(&config["minAdx"]).filter(|value|*value != 0.0).unwrap_or_else(||value("minTrendAdx",18.0)),
            blocked_windows: windows(window_config("blockedWindows", "blocked_windows")),
            allowed_windows: windows(allowed),
            has_allowed_windows: allowed.and_then(Value::as_array).is_some_and(|array|!array.is_empty()),
            weights: WEIGHTS.map(|(name, weight)| numeric(&config["weights"][name]).filter(|value|*value >= 0.0).unwrap_or(weight)),
            allow_threshold: value("allowThreshold",0.75), degrade_threshold: value("degradeThreshold",0.55),
            position_multiplier: numeric(&config["degradePositionMultiplier"]).unwrap_or(0.5),
            require_limit_order: boolean(&config["degradeRequireLimitOrder"], true),
            slippage: value("degradeMaxSlippageTicks",1.0), ttl: value("degradeTtlSeconds",20.0),
        })
    }

    pub(super) fn sources(&self) -> impl Iterator<Item=Source<'a>> + '_ {
        self.trends.iter().filter_map(|trend| trend.source)
    }

    pub(super) fn bind_source(&mut self, source: Source<'_>, bars: &[Bar]) {
        for trend in self.trends.iter_mut().filter(|trend|trend.source == Some(source)) {
            let mut hma = HullMean::new(trend.period);
            trend.points = bars.iter().filter_map(|bar| {
                let average = hma.update(Some(bar.close))?;
                let bias = if bar.close > average { Some("long") }
                    else if bar.close < average { Some("short") } else { None };
                Some((bar.end, bias))
            }).collect();
        }
    }

    pub(super) fn evaluate(&self, bar: Bar, signal: &Value) -> Value {
        let direction = if signal["action"] == "BUY" { "long" } else { "short" };
        let biases = self.trends.iter().map(|trend| {
            let index = trend.points.partition_point(|point|point.0 <= bar.end);
            index.checked_sub(1).and_then(|index|trend.points[index].1)
        }).collect::<Vec<_>>();
        let higher = biases.iter().flatten().copied().next();
        let mut reasons = Vec::new();
        let mut hard = Vec::new();
        let (alignment_state, alignment_score) = self.alignment(direction, &biases, &mut reasons, &mut hard);
        let adx = numeric(&signal["adx"]).filter(|value|*value != 0.0);
        let (regime_state, regime_score) = if let Some(adx) = adx {
            if adx >= self.min_adx {
                reasons.push(format!("Trend regime accepted with ADX {adx:.2}."));
                ("pass", (0.65 + ((adx - self.min_adx) / 20.0).min(0.3)).min(1.0))
            } else {
                reasons.push(format!("ADX {adx:.2} indicates choppy regime."));
                ("soft_fail", (adx / self.min_adx.max(1.0) * 0.45).max(0.2))
            }
        } else {
            reasons.push("ADX unavailable; regime treated as neutral.".into());
            ("unknown", 0.55)
        };
        reasons.push("Entry location inputs missing; location treated as neutral.".into());
        reasons.push("Execution compatibility passed.".into());
        let now = bar.start.div_euclid(60).rem_euclid(1440);
        let (time_state, time_score) = if self.blocked_windows.iter().any(|&window|inside(now,window)) {
            let reason = "Entry falls inside a blocked trading window.".to_owned();
            reasons.push(reason.clone());
            hard.push(reason);
            ("hard_fail", 0.0)
        } else if self.has_allowed_windows && !self.allowed_windows.iter().any(|&window|inside(now,window)) {
            reasons.push("Entry is outside preferred trading windows.".into());
            ("soft_fail", 0.2)
        } else {
            if self.has_allowed_windows { reasons.push("Entry is inside an allowed trading window.".into()); }
            ("pass", 0.8)
        };
        reasons.push("Market context unavailable; context treated as neutral.".into());
        let scores = [alignment_score, regime_score, 0.55, 0.7, time_score, 0.55];
        let total: f64 = self.weights.iter().sum();
        let score = scores.iter().zip(self.weights).map(|(score, weight)|score * weight).sum::<f64>() / if total == 0.0 {1.0} else {total};
        let quantity = numeric(&signal["quantity"]).or_else(||numeric(&signal["targetQuantity"]))
            .filter(|value|*value != 0.0).unwrap_or(1.0);
        let (decision, actions, qty) = if !hard.is_empty() || score < self.degrade_threshold && score < self.allow_threshold {
            ("block", json!({}), 0.0)
        } else if score >= self.allow_threshold {
            ("allow", json!({}), quantity)
        } else {
            ("degrade", json!({"max_position_multiplier":self.position_multiplier,"require_limit_order":self.require_limit_order,
                "cancel_if_slippage_gt_ticks":self.slippage,"ttl_seconds":self.ttl}), (quantity * self.position_multiplier.max(0.0)).max(0.0))
        };
        let confidence = if hard.is_empty() { score } else { score.min(0.35) };
        let scores = WEIGHTS.iter().zip(scores).map(|((key, _), score)|(key.to_string(), json!(round(score,4))))
            .collect::<serde_json::Map<_,_>>();
        json!({"decision":decision,"direction":direction,"score":round(score,4),
            "confidence":round(confidence.clamp(0.0,1.0),4),"reasons":reasons,"actions":actions,
            "diagnostics":{"direction":direction,"primaryBias":direction,"higherTimeframeBias":higher,
                "higherTimeframeBiases":biases,"contextBias":null,"adx":adx,"price":signal["entryPrice"],
                "vwap":null,"atr":numeric(&signal["atr"]),"spreadTicks":null,"estimatedSlippageTicks":null,
                "liquidityScore":null,"hardFailures":hard},
            "scores":scores,"ruleResults":{"mtf_alignment":alignment_state,"regime_filter":regime_state,
                "entry_location":"unknown","execution_check":"pass","time_window":time_state,"market_context":"unknown"},
            "effectiveQty":round(qty,8)})
    }

    fn alignment(&self, direction: &str, biases: &[Option<&str>], reasons: &mut Vec<String>,
                 hard: &mut Vec<String>) -> (&'static str, f64) {
        if !self.require_alignment || !self.higher_alignment { return ("neutral", 0.55); }
        let missing = biases.iter().any(Option::is_none);
        let conflicting = biases.iter().flatten().any(|bias|*bias != direction);
        if biases.len() <= 1 {
            if conflicting {
                append(reasons, hard, "MTF trend alignment conflicts with entry direction.", self.block_misalignment);
                return ("fail", 0.15);
            }
            if biases.first().copied().flatten().is_none() {
                if self.block_missing {
                    append(reasons, hard, "MTF higher-timeframe trend input missing.", true);
                    return ("missing", 0.15);
                }
                reasons.push("MTF trend alignment passed with missing higher-timeframe input treated as neutral.".into());
                return ("pass", 0.75);
            }
        } else {
            if conflicting {
                append(reasons, hard, "MTF higher-timeframe trend alignment conflicts with entry direction.", self.block_misalignment);
            }
            if missing {
                append(reasons, hard, "MTF higher-timeframe trend input missing.", self.block_missing);
            }
            if conflicting || missing {
                return (if conflicting {"fail"} else {"missing"}, if hard.is_empty() {0.55} else {0.15});
            }
        }
        reasons.push("MTF trend alignment passed.".into());
        ("pass", 0.95)
    }
}

fn append(reasons: &mut Vec<String>, hard: &mut Vec<String>, reason: &str, block: bool) {
    reasons.push(reason.into());
    if block { hard.push(reason.into()); }
}
