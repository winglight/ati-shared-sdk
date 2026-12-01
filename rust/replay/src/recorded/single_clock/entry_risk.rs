use std::collections::{BTreeMap, BTreeSet};

use chrono::{DateTime, NaiveDate, NaiveDateTime, SecondsFormat, Utc};
use serde_json::{Value, json};

use crate::{Result, invalid};

pub(super) fn validate_comparison(operator: &str) -> Result<()> {
    if matches!(operator, "is_present" | "is_true" | "is_false" | "eq" | "neq" | "gt" | "gte" | "lt" | "lte") {
        Ok(())
    } else {
        Err(invalid("unsupported historical risk comparison"))
    }
}

pub(super) fn compare(left: &Value, operator: &str, right: &Value) -> bool {
    let comparable = |value: &Value| value.as_f64().or_else(|| value.as_bool().map(|value| f64::from(u8::from(value))));
    let ordering = comparable(left).zip(comparable(right)).and_then(|(left, right)| left.partial_cmp(&right))
        .or_else(|| left.as_str().zip(right.as_str()).map(|(left, right)| left.cmp(right)));
    match operator {
        "is_present" => !left.is_null(),
        "is_true" => left == true,
        "is_false" => left == false,
        _ if left.is_null() || right.is_null() => false,
        "eq" => ordering.map_or(left == right, |order| order.is_eq()),
        "neq" => ordering.map_or(left != right, |order| !order.is_eq()),
        "gt" => ordering.is_some_and(|order| order.is_gt()),
        "gte" => ordering.is_some_and(|order| order.is_ge()),
        "lt" => ordering.is_some_and(|order| order.is_lt()),
        "lte" => ordering.is_some_and(|order| order.is_le()),
        _ => unreachable!("validated historical risk comparison"),
    }
}

fn path<'a>(root: &'a Value, path: &str) -> &'a Value {
    path.trim_matches(['$', '.']).split('.').filter(|key| !key.is_empty())
        .fold(root, |value, key| value.get(key).unwrap_or(&Value::Null))
}

pub(super) struct Decision {
    pub(super) allowed: bool,
    pub(super) reason: String,
    pub(super) metrics: Value,
}

pub(super) struct Predicate {
    left: String,
    operator: String,
    right: Operand,
}

enum Operand {
    Path(String),
    Value(Value),
}

fn text<'a>(params: &'a Value, key: &str) -> Option<&'a str> {
    params[key].as_str().filter(|value| !value.is_empty())
}

pub(super) struct EventBlackout {
    windows: Vec<BlackoutWindow>,
    has_windows: bool,
    require_context: bool,
}

struct BlackoutWindow {
    start: DateTime<Utc>,
    end: DateTime<Utc>,
    label: Value,
}

pub(super) fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64().is_some_and(|value| value != 0.0),
        Value::String(value) => !value.is_empty(),
        Value::Array(value) => !value.is_empty(),
        Value::Object(value) => !value.is_empty(),
    }
}

fn configured_bool(value: &Value) -> bool {
    value.as_str().map_or_else(|| truthy(value), |value| {
        matches!(value.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
    })
}

fn first_value<'a>(input: &'a Value, keys: &[&str]) -> &'a Value {
    keys.iter().map(|key| &input[*key]).find(|value| truthy(value)).unwrap_or(&Value::Null)
}

fn risk_timestamp(value: &Value) -> Option<DateTime<Utc>> {
    let value = value.as_str()?;
    DateTime::parse_from_rfc3339(value).ok().map(|clock| clock.to_utc())
        .or_else(|| NaiveDateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%S%.f").ok().map(|clock| clock.and_utc()))
        .or_else(|| NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S%.f").ok().map(|clock| clock.and_utc()))
        .or_else(|| NaiveDate::parse_from_str(value, "%Y-%m-%d").ok()?.and_hms_opt(0, 0, 0).map(|clock| clock.and_utc()))
}

pub(super) enum OrderMarketGuard {
    Slippage { ticks: Option<f64>, percentage: Option<f64>, require_estimate: bool },
    QuoteAge { seconds: Option<f64>, require_quote: bool },
    LimitBand { reference: Option<f64>, maximum: Option<f64> },
}

impl OrderMarketGuard {
    pub(super) fn compile(kind: &str, params: &Value) -> Option<Self> {
        Some(match kind {
            "slippage_guard" => Self::Slippage {
                ticks: first_number(params, &["maxSlippageTicks", "max_slippage_ticks", "value"]),
                percentage: first_number(params, &["maxSlippagePct", "max_slippage_pct", "maxSlippagePercent"]),
                require_estimate: configured_bool(&params["requireEstimate"]),
            },
            "stale_quote_reject" => Self::QuoteAge {
                seconds: first_number(params, &["rejectIfStaleQuoteSeconds", "maxQuoteAgeSeconds",
                    "max_age_seconds", "maxAgeSeconds", "value"])
                    .or_else(|| first_number(params, &["staleQuoteRejectMs", "stale_quote_reject_ms"]).map(|ms| ms / 1000.0)),
                require_quote: configured_bool(&params["requireQuoteTimestamp"]),
            },
            "limit_price_band" => Self::LimitBand {
                reference: first_number(params, &["referencePrice", "reference_price"]),
                maximum: first_number(params, &["maxDistancePoints", "max_distance_points", "maxPriceOffset", "value"])
                    .or_else(|| first_number(params, &["maxDistanceTicks", "max_distance_ticks", "maxTicks"])
                        .zip(first_number(params, &["tickSize", "tick_size"])).map(|(ticks, size)| ticks * size)),
            },
            _ => return None,
        })
    }

    fn evaluate(&self, signal: &Value) -> (&'static str, String, Value) {
        match *self {
            Self::Slippage { ticks, percentage, require_estimate } => {
                let estimate_ticks = first_number(signal, &["slippageTicks", "estimatedSlippageTicks", "estimated_slippage_ticks"]);
                let estimate_pct = first_number(signal, &["slippagePct", "slippagePercent", "estimatedSlippagePct"]);
                let mut metrics = json!({"slippageTicks":estimate_ticks, "maxSlippageTicks":ticks,
                    "slippagePct":estimate_pct, "maxSlippagePct":percentage});
                let (decision, reason) = if ticks.is_none() && percentage.is_none() {
                    ("not_evaluated", "slippage guard not evaluated: max slippage threshold unavailable")
                } else if estimate_ticks.is_none() && estimate_pct.is_none() {
                    metrics["requireEstimate"] = json!(require_estimate);
                    if require_estimate { ("block", "slippage guard requires estimate that is unavailable") }
                    else { ("not_evaluated", "slippage guard not evaluated: slippage estimate unavailable") }
                } else if estimate_ticks.zip(ticks).is_some_and(|(estimate, maximum)| estimate > maximum)
                    || estimate_pct.zip(percentage).is_some_and(|(estimate, maximum)| estimate > maximum)
                {
                    ("block", "estimated slippage exceeds configured maximum")
                } else {
                    ("allow", "slippage guard passed")
                };
                (decision, reason.to_owned(), metrics)
            }
            Self::QuoteAge { seconds, require_quote } => {
                let age = first_number(signal, &["quoteAgeSeconds", "quote_age_seconds", "marketDataAgeSeconds", "dataAgeSeconds"])
                    .or_else(|| {
                        let observed = risk_timestamp(first_value(signal, &["quoteTimestamp", "quote_timestamp",
                            "marketDataTimestamp", "market_data_timestamp", "sourceTimestamp"]))?;
                        let elapsed = risk_timestamp(&signal["timestamp"])? - observed;
                        Some(elapsed.num_microseconds()?.max(0) as f64 / 1_000_000.0)
                    });
                let mut metrics = json!({"quoteAgeSeconds":age, "maxQuoteAgeSeconds":seconds});
                let Some((age, maximum)) = age.zip(seconds) else {
                    metrics["requireQuoteTimestamp"] = json!(require_quote);
                    let (decision, reason) = if require_quote {
                        ("block", "stale quote reject requires quote timestamp that is unavailable")
                    } else {
                        ("not_evaluated", "stale quote reject not evaluated: quote age or threshold unavailable")
                    };
                    return (decision, reason.to_owned(), metrics);
                };
                if age > maximum {
                    let age = super::lifecycle::risk_amount(age);
                    let maximum = super::lifecycle::risk_amount(maximum);
                    ("block", format!("quote age {age}s exceeds max {maximum}s"), metrics)
                } else {
                    ("allow", "stale quote reject passed".to_owned(), metrics)
                }
            }
            Self::LimitBand { reference, maximum } => {
                let limit = first_number(signal, &["limitPrice", "limit_price", "orderLimitPrice"]);
                let (reference, reference_source) = if reference.is_some() {
                    (reference, "params.referencePrice".to_owned())
                } else {
                    ["lastPrice", "last", "mid", "mark", "bid", "ask", "price", "close"].into_iter()
                        .find_map(|key| super::lifecycle::numeric(&signal[key]).map(|price| (Some(price), format!("signal.{key}"))))
                        .unwrap_or((None, "params.referencePrice".to_owned()))
                };
                let mut metrics = json!({"limitPrice":limit, "referencePrice":reference,
                    "referenceSource":reference_source, "maxDistancePoints":maximum});
                let Some(((limit, reference), maximum)) = limit.zip(reference).zip(maximum) else {
                    return ("not_evaluated", "limit price band not evaluated: limit price, reference, or threshold unavailable".into(), metrics);
                };
                let distance = (limit - reference).abs();
                metrics["distancePoints"] = json!(distance);
                if distance > maximum {
                    let distance = super::lifecycle::risk_amount(distance);
                    let maximum = super::lifecycle::risk_amount(maximum);
                    ("block", format!("limit price distance {distance} exceeds max {maximum}"), metrics)
                } else {
                    ("allow", "limit price band passed".into(), metrics)
                }
            }
        }
    }

    pub(super) fn blocked(&self, signal: &Value) -> bool {
        self.evaluate(signal).0 == "block"
    }

    pub(super) fn evidence(&self, id: &str, signal: &Value) -> Value {
        let (decision, reason, metrics) = self.evaluate(signal);
        let kind = match self {
            Self::Slippage {..} => "slippage_guard",
            Self::QuoteAge {..} => "stale_quote_reject",
            Self::LimitBand {..} => "limit_price_band",
        };
        json!({"ruleId":id, "type":kind, "scope":"order", "decision":decision, "reason":reason, "metrics":metrics})
    }
}

fn first_number(source: &Value, keys: &[&str]) -> Option<f64> {
    keys.iter().find_map(|key| super::lifecycle::numeric(&source[*key]))
}

pub(super) enum SignalGuard {
    LossStreak { maximum: Option<f64>, require_input: bool },
    DataAge { maximum: Option<f64>, require_timestamp: bool },
    Regime { allowed: BTreeSet<String>, blocked: BTreeSet<String> },
}

impl SignalGuard {
    pub(super) fn compile(kind: &str, params: &Value) -> Option<Self> {
        Some(match kind {
            "loss_streak_gate" => Self::LossStreak {
                maximum: first_number(params, &["maxLossStreak", "max_loss_streak", "maxConsecutiveLosses", "threshold", "value"]),
                require_input: configured_bool(&params["requireInput"]),
            },
            "market_data_freshness_gate" => Self::DataAge {
                maximum: first_number(params, &["maxAgeSeconds", "max_age_seconds", "value"]),
                require_timestamp: configured_bool(&params["requireTimestamp"]),
            },
            "regime_filter_gate" => Self::Regime {
                allowed: regime_set(first_value(params, &["allowedRegimes", "allowed_regimes"])),
                blocked: regime_set(first_value(params, &["blockedRegimes", "blocked_regimes"])),
            },
            _ => return None,
        })
    }

    fn evaluate(&self, signal: &Value) -> (&'static str, String, Value) {
        use super::lifecycle::risk_amount;

        match self {
            Self::LossStreak { maximum, require_input } => {
                let losses = first_number(signal, &["lossStreak", "loss_streak", "consecutiveLosses", "consecutive_losses"]);
                let mut metrics = json!({"lossStreak":losses, "maxLossStreak":maximum});
                let Some((losses, maximum)) = losses.zip(*maximum) else {
                    metrics["requireInput"] = json!(require_input);
                    let (decision, reason) = if *require_input {
                        ("block", "loss streak gate requires streak input that is unavailable")
                    } else {
                        ("not_evaluated", "loss streak gate not evaluated: streak input or threshold unavailable")
                    };
                    return (decision, reason.into(), metrics);
                };
                if losses >= maximum {
                    ("block", format!("loss streak {} breaches max {}", risk_amount(losses), risk_amount(maximum)), metrics)
                } else {
                    ("allow", "loss streak gate passed".into(), metrics)
                }
            }
            Self::DataAge { maximum, require_timestamp } => {
                let age = risk_timestamp(&signal["timestamp"]).zip(risk_timestamp(first_value(signal,
                    &["marketDataTimestamp", "market_data_timestamp", "sourceTimestamp", "barTimestamp", "timestamp"])))
                    .and_then(|(signal, source)| (signal - source).num_microseconds())
                    .map(|elapsed| elapsed.max(0) as f64 / 1_000_000.0);
                let Some(age) = age else {
                    let (decision, reason) = if *require_timestamp {
                        ("block", "market data timestamp is required but unavailable")
                    } else {
                        ("not_evaluated", "market data freshness not evaluated: missing timestamp input")
                    };
                    return (decision, reason.into(), json!({"maxAgeSeconds":maximum,"requireTimestamp":require_timestamp}));
                };
                let metrics = json!({"ageSeconds":age,"maxAgeSeconds":maximum});
                if let Some(maximum) = maximum.filter(|limit| age > *limit) {
                    ("block", format!("market data age {}s exceeds max {}s", risk_amount(age), risk_amount(maximum)), metrics)
                } else {
                    ("allow", "market data freshness passed".into(), metrics)
                }
            }
            Self::Regime { allowed, blocked } => {
                let value = first_value(signal, &["regime", "marketRegime", "trendRegime"]);
                let regime = if value.is_null() { String::new() } else { regime_label(value) };
                let regime = regime.trim();
                let mut metrics = json!({"allowedRegimes":allowed,"blockedRegimes":blocked});
                if regime.is_empty() {
                    return ("not_evaluated", "regime filter not evaluated: signal has no regime input".into(), metrics);
                }
                metrics["regime"] = json!(regime);
                let key = regime.to_lowercase();
                if blocked.contains(&key) || !allowed.is_empty() && !allowed.contains(&key) {
                    ("block", format!("regime '{regime}' is not allowed"), metrics)
                } else {
                    ("allow", "regime filter passed".into(), metrics)
                }
            }
        }
    }

    pub(super) fn blocked(&self, signal: &Value) -> bool {
        self.evaluate(signal).0 == "block"
    }

    pub(super) fn evidence(&self, id: &str, kind: &str, signal: &Value) -> Value {
        let (decision, reason, metrics) = self.evaluate(signal);
        json!({"ruleId":id,"type":kind,"scope":"preEntry","decision":decision,"reason":reason,"metrics":metrics})
    }
}

fn regime_label(value: &Value) -> String {
    match value {
        Value::String(label) => label.clone(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Null => "None".into(),
        _ => value.to_string(),
    }
}

fn regime_set(value: &Value) -> BTreeSet<String> {
    if value.is_null() { return BTreeSet::new(); }
    let values = value.as_array().map_or(std::slice::from_ref(value), Vec::as_slice);
    values.iter().map(|item| regime_label(item).trim().to_lowercase()).filter(|label| !label.is_empty()).collect()
}

pub(super) struct OrderSpacing {
    window: f64,
    side_aware: bool,
}

impl OrderSpacing {
    pub(super) fn compile(params: &Value) -> Self {
        Self {
            window: first_number(params, &["windowSeconds", "window_seconds", "cooldownSeconds", "cooldown_seconds", "value"])
                .unwrap_or(0.0),
            side_aware: params["sideAware"].is_null()
                || params["sideAware"].as_str().is_some_and(|value| value.trim().is_empty())
                || configured_bool(&params["sideAware"]),
        }
    }

    fn identity(signal: &Value) -> (String, String) {
        let symbol = signal["symbol"].as_str().unwrap_or_default().trim().to_uppercase();
        let action = first_value(signal, &["action", "side"]).as_str().unwrap_or_default().trim().to_uppercase();
        (symbol.clone(), format!("{symbol}|{action}"))
    }

    pub(super) fn record(orders: &mut BTreeMap<String, DateTime<Utc>>, signal: &Value) {
        let Some(timestamp) = risk_timestamp(&signal["timestamp"]) else { return; };
        let (symbol, key) = Self::identity(signal);
        if !symbol.is_empty() && key.len() > symbol.len() + 1 {
            orders.insert(symbol, timestamp);
            orders.insert(key, timestamp);
        }
    }

    fn observation<'a>(&self, signal: &Value, orders: Option<&'a BTreeMap<String, DateTime<Utc>>>)
        -> (String, Option<&'a DateTime<Utc>>, Option<f64>)
    {
        let (symbol, sided) = Self::identity(signal);
        let key = if self.side_aware { sided } else { symbol.clone() };
        let previous = orders.and_then(|orders| orders.get(&key).or_else(|| orders.get(&symbol)));
        let elapsed = risk_timestamp(&signal["timestamp"]).zip(previous).and_then(|(now, prior)| {
            Some((now - *prior).num_microseconds()?.max(0) as f64 / 1_000_000.0)
        });
        (key, previous, elapsed)
    }

    pub(super) fn blocked(&self, signal: &Value, orders: Option<&BTreeMap<String, DateTime<Utc>>>) -> bool {
        self.observation(signal, orders).2.is_some_and(|elapsed| elapsed <= self.window)
    }

    pub(super) fn evidence(&self, id: &str, kind: &str, scope: &str, signal: &Value,
                           orders: Option<&BTreeMap<String, DateTime<Utc>>>) -> Value {
        let (key, previous, elapsed) = self.observation(signal, orders);
        let mut metrics = json!({"key":key,"windowSeconds":self.window,
            "lastTimestamp":previous.map(|time| time.to_rfc3339_opts(
                if time.timestamp_subsec_micros() == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros }, false))});
        if let Some(elapsed) = elapsed { metrics["elapsedSeconds"] = json!(elapsed); }
        let blocked = elapsed.is_some_and(|elapsed| elapsed <= self.window);
        let reason = match (kind, blocked) {
            ("duplicate_order_guard", true) => "duplicate order guard blocked repeated signal",
            ("duplicate_order_guard", false) => "duplicate order guard passed",
            (_, true) => "cooldown after order blocked signal",
            (_, false) => "cooldown after order passed",
        };
        json!({"ruleId":id,"type":kind,"scope":scope,"decision":if blocked {"block"}else{"allow"},"reason":reason,"metrics":metrics})
    }
}

impl EventBlackout {
    pub(super) fn compile(params: &Value) -> Self {
        let mut has_windows = false;
        let mut windows = Vec::new();
        let mut record = |window: &Value| {
            if !window.is_object() { return; }
            has_windows = true;
            let start = risk_timestamp(first_value(window, &["start", "startTime"]));
            let end = risk_timestamp(first_value(window, &["end", "endTime"]));
            if let Some((start, end)) = start.zip(end) {
                windows.push(BlackoutWindow { start, end, label: first_value(window, &["label", "name"]).clone() });
            }
        };
        if let Some(rows) = first_value(params, &["windows", "blackoutWindows", "blackout_windows"]).as_array() {
            for row in rows { record(row); }
        } else if !first_value(params, &["start", "startTime", "end", "endTime"]).is_null() {
            record(params);
        }
        Self { windows, has_windows, require_context: configured_bool(&params["requireContext"]) }
    }

    fn observed<'a>(&'a self, stamp: i64, signal: &Value) -> (bool, bool, Option<&'a BlackoutWindow>) {
        let fields = ["eventBlackoutActive", "event_blackout_active", "blackoutActive", "blackout_active"];
        let active = configured_bool(first_value(signal, &fields));
        let matched = DateTime::from_timestamp(stamp, 0).and_then(|clock| {
            self.windows.iter().find(|window| window.start <= clock && clock <= window.end)
        });
        let missing = !active && !self.has_windows && !fields.iter().any(|field| signal.get(*field).is_some());
        (active, missing, matched)
    }

    pub(super) fn blocks(&self, stamp: i64, signal: &Value) -> bool {
        let (active, missing, matched) = self.observed(stamp, signal);
        active || matched.is_some() || missing && self.require_context
    }

    pub(super) fn evidence(&self, id: &str, scope: &str, stamp: i64, signal: &Value) -> Value {
        let (active, missing, matched) = self.observed(stamp, signal);
        let name = first_value(signal, &["eventName", "event_name", "blackoutEvent"])
            .as_str().map(str::trim).filter(|value| !value.is_empty());
        let clock = |value: DateTime<Utc>| value.to_rfc3339_opts(
            if value.timestamp_subsec_micros() == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros }, false);
        let (decision, reason, metrics) = if missing {
            let (decision, reason) = if self.require_context {
                ("block", "event blackout requires context that is unavailable")
            } else { ("not_evaluated", "event blackout not evaluated: no blackout context or windows") };
            (decision, reason, json!({"eventBlackoutActive":null,"matchedWindow":null,"eventName":name,
                                     "requireContext":self.require_context}))
        } else {
            let (decision, reason) = if active || matched.is_some() { ("block", "event blackout is active") }
                else { ("allow", "event blackout gate passed") };
            (decision, reason, json!({"eventBlackoutActive":active,"eventName":name,
                "matchedWindow":matched.map(|window| json!({"start":clock(window.start),"end":clock(window.end),"label":window.label}))}))
        };
        json!({"ruleId":id,"type":"event_blackout_gate","scope":scope,"decision":decision,"reason":reason,"metrics":metrics})
    }
}

impl Predicate {
    pub(super) fn compile(params: &Value) -> Result<Self> {
        let left = text(params, "path").or_else(|| text(params, "leftPath")).map(str::to_owned)
            .or_else(|| text(params, "feature").map(str::trim).filter(|name| !name.is_empty())
                .map(|name| format!("signal.metadata.{name}")))
            .unwrap_or_else(|| "signalFeatureSnapshot".to_owned());
        let operator = text(params, "operator").unwrap_or("is_true");
        validate_comparison(operator)?;
        let right = if let Some(value) = params.get("value") {
            Operand::Value(value.clone())
        } else {
            Operand::Path(text(params, "rightPath").unwrap_or("").to_owned())
        };
        Ok(Self { left, operator: operator.to_owned(), right })
    }

    pub(super) fn evaluate(&self, context: &Value) -> Decision {
        let left = path(context, &self.left);
        let right = match &self.right {
            Operand::Value(value) => value,
            Operand::Path(key) => path(context, key),
        };
        let allowed = compare(left, &self.operator, right);
        Decision { allowed, reason: if allowed { "feature predicate passed" } else { "feature predicate blocked entry" }.to_owned(),
            metrics: json!({"path":self.left,"operator":self.operator,"left":left,"right":right}) }
    }
}

fn number(value: &Value) -> Option<f64> {
    super::lifecycle::numeric(value).filter(|value| value.is_finite())
}

pub(super) struct ReferenceDistance {
    reference: String,
    tick: f64,
    buffer: f64,
    min_points: f64,
    max_points: Option<f64>,
    min_atr: f64,
    max_atr: Option<f64>,
}

fn reference_path(params: &Value) -> String {
    let name = text(params, "reference").map(str::trim).filter(|name| !name.is_empty()).unwrap_or("structureExtreme");
    text(params, "referencePath").map_or_else(|| format!("signal.referenceLevels.{name}"), str::to_owned)
}

impl ReferenceDistance {
    pub(super) fn compile(params: &Value) -> Self {
        Self {
            reference: reference_path(params),
            tick: number(&params["tickSize"]).filter(|tick| *tick != 0.0).unwrap_or(0.25),
            buffer: number(&params["bufferTicks"]).unwrap_or(0.0),
            min_points: number(&params["minPoints"]).unwrap_or(0.0),
            max_points: number(&params["maxPoints"]),
            min_atr: number(&params["minAtrMultiple"]).unwrap_or(0.0),
            max_atr: number(&params["maxAtrMultiple"]),
        }
    }

    pub(super) fn evaluate(&self, context: &Value) -> Decision {
        let signal = &context["signal"];
        let reference = number(path(context, &self.reference));
        let entry = number(&signal["entryPrice"]).filter(|price| *price != 0.0).or_else(|| number(&signal["price"]));
        let (Some(reference), Some(entry)) = (reference, entry) else {
            return Decision {allowed:false, reason:"required stop reference or entry price is missing".to_owned(),
                metrics:json!({"referencePath":self.reference,"reference":reference,"entryPrice":entry})};
        };
        let side = text(signal, "side");
        let long = matches!(side.unwrap_or("long").to_ascii_lowercase().as_str(), "buy" | "long");
        let direction = if long { 1.0 } else { -1.0 };
        let tick = number(&context["instrument"]["tickSize"]).filter(|tick| *tick != 0.0).unwrap_or(self.tick);
        let stop = reference - direction * self.buffer * tick;
        let distance = (entry - stop) * direction;
        let atr = number(&context["market"]["atr"]);
        let allowed = distance > 0.0 && distance >= self.min_points && self.max_points.is_none_or(|max| distance <= max)
            && atr.is_none_or(|atr| distance >= atr * self.min_atr && self.max_atr.is_none_or(|max| distance <= atr * max));
        let reason = if allowed {
            "reference stop distance passed".to_owned()
        } else if distance <= 0.0 {
            format!("{} reference stop must be {} entry price", side.unwrap_or("position").to_uppercase(),
                if long { "below" } else { "above" })
        } else {
            "reference stop distance is outside the allowed band".to_owned()
        };
        Decision {allowed,reason,
            metrics:json!({"effectiveStopPrice":stop,"riskDistance":distance,"referencePrice":reference,
                "atr":atr,"minPoints":self.min_points,"maxPoints":self.max_points})}
    }
}

pub(super) struct PositionBudget {
    reference: String,
    fixed: Option<f64>,
    risk_pct: f64,
    point_value: Option<f64>,
    costs: f64,
    cap: Option<f64>,
}

impl PositionBudget {
    pub(super) fn compile(params: &Value) -> Self {
        Self {
            reference: reference_path(params),
            fixed: number(&params["riskBudget"]),
            risk_pct: number(&params["riskPct"]).unwrap_or(0.0),
            point_value: number(&params["pointValue"]).filter(|value| *value != 0.0),
            costs: number(&params["commissionPerUnit"]).unwrap_or(0.0) + number(&params["slippagePerUnit"]).unwrap_or(0.0),
            cap: number(&params["maxQuantity"]).filter(|value| *value != 0.0),
        }
    }

    pub(super) fn evaluate(&self, context: &Value, multiplier: f64) -> Decision {
        let signal = &context["signal"];
        let equity = number(&context["account"]["equity"]);
        let distance = number(&context["risk"]["riskDistance"]).filter(|value| *value != 0.0)
            .or_else(|| number(&signal["riskDistance"])).or_else(|| {
                let entry = number(&signal["entryPrice"]).filter(|value| *value != 0.0).or_else(|| number(&signal["price"]));
                let direction = match text(signal, "side").unwrap_or("long").to_ascii_lowercase().as_str() {
                    "buy" | "long" => 1.0,
                    _ => -1.0,
                };
                entry.zip(number(path(context, &self.reference))).map(|(entry, reference)| (entry - reference) * direction)
            });
        let point_value = number(&context["instrument"]["pointValue"]).filter(|value| *value != 0.0)
            .or(self.point_value).unwrap_or(multiplier);
        let invalid = match distance {
            None => Some("risk-budget sizing risk distance is missing"),
            Some(distance) if distance <= 0.0 => Some("risk-budget sizing risk distance must be positive"),
            _ if point_value <= 0.0 => Some("risk-budget sizing point value must be positive"),
            _ if self.fixed.is_none() && equity.is_none_or(|equity| equity <= 0.0) =>
                Some("risk-budget sizing account equity must be positive when fixed risk budget is not set"),
            _ if self.fixed.is_none() && self.risk_pct <= 0.0 =>
                Some("risk-budget sizing riskPct must be positive when fixed risk budget is not set"),
            _ => None,
        };
        if let Some(reason) = invalid {
            return Decision {allowed:false,reason:reason.to_owned(),metrics:json!({
                "equity":equity,"riskDistance":distance,"pointValue":point_value,"riskPct":self.risk_pct,"riskBudget":self.fixed})};
        }
        let budget = self.fixed.unwrap_or_else(|| equity.expect("validated account equity") * self.risk_pct);
        let unit = distance.expect("validated risk distance") * point_value + self.costs;
        let quantity = if unit == 0.0 {
            0.0
        } else {
            // Python's floating // uses the remainder before rounding the quotient.
            let remainder = budget % unit;
            let truncated = ((budget - remainder) / unit).round();
            truncated - f64::from(remainder != 0.0 && remainder.is_sign_negative() != unit.is_sign_negative())
        };
        let quantity = self.cap.map_or(quantity, |cap| cap.trunc().min(quantity));
        let allowed = quantity >= 1.0;
        Decision {allowed,reason:if allowed {"risk-budget sizing passed"} else {"risk budget cannot fund one unit"}.to_owned(),
            metrics:json!({"riskBudget":budget,"riskPerUnit":unit,"effectiveQuantity":quantity as i64})}
    }
}
