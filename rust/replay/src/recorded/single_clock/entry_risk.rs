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

fn truthy(value: &Value) -> bool {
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

fn blackout_timestamp(value: &Value) -> Option<DateTime<Utc>> {
    let value = value.as_str()?;
    DateTime::parse_from_rfc3339(value).ok().map(|clock| clock.to_utc())
        .or_else(|| NaiveDateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%S%.f").ok().map(|clock| clock.and_utc()))
        .or_else(|| NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S%.f").ok().map(|clock| clock.and_utc()))
        .or_else(|| NaiveDate::parse_from_str(value, "%Y-%m-%d").ok()?.and_hms_opt(0, 0, 0).map(|clock| clock.and_utc()))
}

impl EventBlackout {
    pub(super) fn compile(params: &Value) -> Self {
        let mut has_windows = false;
        let mut windows = Vec::new();
        let mut record = |window: &Value| {
            if !window.is_object() { return; }
            has_windows = true;
            let start = blackout_timestamp(first_value(window, &["start", "startTime"]));
            let end = blackout_timestamp(first_value(window, &["end", "endTime"]));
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
