use std::collections::BTreeMap;

use chrono::{DateTime, NaiveDate, NaiveTime, SecondsFormat, Utc};
use chrono_tz::America::Chicago;
use serde_json::{Value, json};

use crate::backtest_analysis::random::Random;

pub(in crate::recorded) const OBJECTIVE: &str = "maximize_prop_monthly_target_success_probability";
pub(in crate::recorded) const TEMPLATE: &str = "run_template.topstep_50k_combine";

#[derive(Default)]
pub(in crate::recorded) struct ReplayPath {
    pub(in crate::recorded) points: Vec<Point>,
    pub(in crate::recorded) transitions: Vec<Value>,
}

#[derive(Clone, Copy)]
pub(crate) struct Point {
    time: DateTime<Utc>,
    equity: f64,
}

impl Point {
    pub(in crate::recorded) fn bar(time: i64, equity: f64) -> Self {
        Self { time: DateTime::from_timestamp(time, 0).expect("validated replay clock"), equity }
    }

    pub(crate) fn from_value(row: &Value) -> Option<Self> {
        let time = row["timestamp"].as_str().filter(|stamp| !stamp.is_empty()).or_else(|| row["time"].as_str())?;
        let time = DateTime::parse_from_rfc3339(time).or_else(|_| {
            DateTime::parse_from_rfc3339(&format!("{time}+00:00"))
        }).map(|stamp|stamp.to_utc()).ok().or_else(|| {
            NaiveDate::parse_from_str(time, "%Y-%m-%d").ok()?.and_hms_opt(0,0,0).map(|stamp|stamp.and_utc())
        })?;
        let equity = if row["equity"].is_null() { number(&row["value"])? } else { number(&row["equity"])? };
        Some(Self { time, equity })
    }
}

#[derive(Clone, Copy)]
struct DayBlock {
    minimum: f64,
    ending: f64,
}

struct Rules<'a> {
    by_type: BTreeMap<&'a str, Vec<&'a Value>>,
}

fn number(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str()?.parse().ok()).filter(|number| number.is_finite())
}

fn amount(rule: &Value) -> Option<f64> {
    number(&rule["params"]["amount"])
}

impl<'a> Rules<'a> {
    fn new(spec: &'a Value) -> Self {
        let mut by_type = BTreeMap::<_, Vec<_>>::new();
        for rule in spec["rules"].as_object().into_iter().flat_map(|groups| groups.values())
            .filter_map(Value::as_array).flatten().filter(|rule| rule["enabled"] != false)
        {
            if let Some(kind) = rule["type"].as_str() {
                by_type.entry(kind).or_default().push(rule);
            }
        }
        Self { by_type }
    }

    fn rules(&self, kind: &str) -> &[&'a Value] {
        self.by_type.get(kind).map(Vec::as_slice).unwrap_or_default()
    }

    fn floor(&self, initial: f64) -> Option<Floor<'a>> {
        let rule = *self.rules("equity_floor").first()?;
        Some(Floor {
            rule,
            amount: amount(rule).unwrap_or(0.0),
            upper_lock: number(&rule["params"]["upperLock"]).filter(|value| *value != 0.0).unwrap_or(initial),
        })
    }

    fn daily_loss(&self) -> Option<f64> {
        self.rules("period_loss_limit").iter()
            .find(|rule| rule["params"]["window"] == "trading_session")
            .and_then(|rule| amount(rule)).filter(|amount| *amount != 0.0).map(f64::abs)
    }
}

#[derive(Clone, Copy)]
struct Floor<'a> {
    rule: &'a Value,
    amount: f64,
    upper_lock: f64,
}

impl Floor<'_> {
    fn advance(self, floor: f64, closing_balance: f64) -> f64 {
        if self.amount > 0.0 { floor.max(closing_balance - self.amount).min(self.upper_lock) } else { floor }
    }
}

fn session(time: DateTime<Utc>) -> NaiveDate {
    let local = time.with_timezone(&Chicago);
    let day = local.date_naive();
    let reopen = NaiveTime::from_hms_opt(17, 0, 0).unwrap();
    if local.time() >= reopen { day.succ_opt().expect("validated replay date") } else { day }
}

fn groups(path: &[Point]) -> BTreeMap<NaiveDate, Vec<Point>> {
    let mut days: BTreeMap<_, Vec<_>> = BTreeMap::new();
    for point in path {
        days.entry(session(point.time)).or_default().push(*point);
    }
    for points in days.values_mut() {
        points.sort_by_key(|point| point.time);
    }
    days
}

pub(crate) fn grouped_equity(path: &[Point]) -> impl Iterator<Item = Vec<f64>> {
    groups(path).into_values().map(|points| points.into_iter().map(|point| point.equity).collect())
}

fn analyze_path(rules: &Rules<'_>, path: &[Point], initial: f64) -> (Value, Vec<DayBlock>) {
    if path.is_empty() {
        return (json!({"status":"blocked","passed":false,"reason":"intraday equity path is required",
            "requirements":[],"metrics":{"intradayPathPointCount":0}}), Vec::new());
    }
    let floor_rule = rules.floor(initial);
    let daily_loss = rules.daily_loss();
    let mut floor = initial_floor(floor_rule, initial);
    let mut breach = None;
    let mut minimum_distance = f64::INFINITY;
    let mut balance = initial;
    let mut locked = 0;
    let mut best_day: f64 = 0.0;
    let mut results = Vec::new();
    let mut blocks = Vec::new();
    for (day, points) in groups(path) {
        let ending = points.last().expect("nonempty session").equity;
        let mut minimum = f64::INFINITY;
        for point in points {
            minimum = minimum.min(point.equity);
            minimum_distance = minimum_distance.min(point.equity - floor);
            if let Some(rule) = floor_rule && breach.is_none() && point.equity <= floor {
                breach = Some(json!({"ruleId":rule.rule["ruleId"],"timestamp":point.time.to_rfc3339_opts(
                    if point.time.timestamp_subsec_micros() == 0 { SecondsFormat::Secs } else { SecondsFormat::Micros }, false),
                    "equity":point.equity,"floor":floor}));
            }
        }
        let pnl = ending - balance;
        let loss_locked = daily_loss.is_some_and(|limit| minimum - balance <= -limit);
        locked += usize::from(loss_locked);
        best_day = best_day.max(pnl);
        results.push(json!({"sessionDate":day.to_string(),"startBalance":balance,"endingBalance":ending,
            "netPnl":pnl,"minimumEquity":minimum,"sessionLock":loss_locked,"equityFloor":floor}));
        blocks.push(DayBlock {minimum:minimum - balance, ending:pnl});
        if let Some(rule) = floor_rule {
            floor = rule.advance(floor, ending);
        }
        balance = ending;
    }
    let profit = balance - initial;
    let ratio = best_day_ratio(best_day, profit);
    let mut requirements = Vec::new();
    if let Some(floor) = floor_rule {
        requirements.push(requirement(floor.rule, "equity_floor", "hard_breach", breach.is_none(),
            json!(minimum_distance), 0.0, false));
    }
    for rule in rules.rules("period_profit_objective") {
        if let Some(target) = amount(rule).filter(|value| *value > 0.0) {
            requirements.push(requirement(rule, "period_profit_objective", "objective", profit >= target, json!(profit), target, true));
        }
    }
    for rule in rules.rules("best_period_ratio") {
        if let Some(target) = number(&rule["params"]["maxRatio"]) {
            requirements.push(requirement(rule, "best_period_ratio", "objective", ratio.is_some_and(|ratio| ratio <= target),
                json!(ratio), target, false));
        }
    }
    for kind in ["period_loss_limit", "period_profit_cap"] {
        for rule in rules.rules(kind).iter().filter(|rule| rule["params"]["window"] == "calendar_month") {
            if let Some(target) = amount(rule).filter(|value| *value > 0.0) {
                let met = if kind == "period_loss_limit" { profit > -target } else { profit < target };
                requirements.push(requirement(rule, kind, "local_guard", met, json!(profit), target, true));
            }
        }
    }
    let objectives = requirements.iter().filter(|item| item["classification"] == "objective");
    let passed = breach.is_none() && objectives.clone().next().is_some() && objectives.into_iter().all(|row| row["met"] == true);
    let (status, reason) = if breach.is_some() {
        ("failed", "hard rule breached")
    } else if passed {
        ("passed", "all objectives met")
    } else {
        ("incomplete", "one or more objectives are not met")
    };
    (json!({"status":status,"passed":passed,"reason":reason,"requirements":requirements,"breach":breach,
        "dailyResults":results,"metrics":{"intradayPathPointCount":path.len(),"endingBalance":balance,"totalNetProfit":profit,
            "bestDayProfit":best_day,"bestDayRatio":ratio,"sessionLockCount":locked,
            "minimumDistanceToEquityFloor":minimum_distance.is_finite().then_some(minimum_distance)}}), blocks)
}

fn requirement(rule: &Value, kind: &str, classification: &str, met: bool, value: Value, target: f64, with_window: bool) -> Value {
    let mut output = json!({"ruleId":rule["ruleId"],"type":kind,
        "classification":rule["params"].get("classification").cloned().unwrap_or_else(|| json!(classification)),
        "met":met,"value":value,"threshold":target});
    if with_window { output["window"] = rule["params"]["window"].clone(); }
    output
}

fn initial_floor(rule: Option<Floor<'_>>, initial: f64) -> f64 {
    rule.filter(|rule| rule.amount > 0.0).map_or(f64::NEG_INFINITY, |rule| initial - rule.amount)
}

fn best_day_ratio(best_day: f64, profit: f64) -> Option<f64> {
    (profit > 0.0).then(|| best_day / profit)
}

struct Bootstrap<'a> {
    blocks: &'a [DayBlock],
    floor_rule: Option<Floor<'a>>,
    initial: f64,
    daily_loss: Option<f64>,
    target: Option<f64>,
    consistency: Option<f64>,
    iterations: usize,
    seed: i64,
    horizon: usize,
}

impl Bootstrap<'_> {
    fn scenario(&self, multiplier: f64) -> Value {
        const OUTCOMES: [&str; 7] = ["passed", "failed", "incomplete", "hard_breach", "session_lock", "profit_target_miss", "consistency_miss"];
        let stressed = |delta| if delta < 0.0 { delta * multiplier } else { delta };
        // The loss transformation is monotone. Each sampled session only needs its minimum and closing deltas.
        let blocks: Vec<_> = self.blocks.iter().map(|block| DayBlock {
            minimum: stressed(block.minimum), ending: stressed(block.ending),
        }).collect();
        let mut rng = Random::seeded(self.seed.into());
        let mut counts = [0usize; OUTCOMES.len()];
        let mut profits = Vec::with_capacity(self.iterations);
        for _ in 0..self.iterations {
            let mut balance = self.initial;
            let mut floor = initial_floor(self.floor_rule, self.initial);
            let mut hard_breach = false;
            let mut session_lock = false;
            let mut best_day: f64 = 0.0;
            for _ in 0..self.horizon {
                let block = blocks[rng.index(blocks.len())];
                let minimum = balance + block.minimum;
                if self.floor_rule.is_some() && minimum <= floor {
                    hard_breach = true;
                    break;
                }
                session_lock |= self.daily_loss.is_some_and(|limit| minimum - balance <= -limit);
                best_day = best_day.max(block.ending);
                balance += block.ending;
                if let Some(rule) = self.floor_rule {
                    floor = rule.advance(floor, balance);
                }
            }
            let profit = balance - self.initial;
            let target_met = self.target.is_none_or(|target| profit >= target);
            let consistency_met = self.consistency.is_none_or(|limit| best_day_ratio(best_day, profit).is_some_and(|ratio| ratio <= limit));
            counts[if hard_breach { 1 } else if target_met && consistency_met { 0 } else { 2 }] += 1;
            counts[3] += usize::from(hard_breach);
            counts[4] += usize::from(session_lock);
            counts[5] += usize::from(!target_met);
            counts[6] += usize::from(!consistency_met);
            profits.push(profit);
        }
        profits.sort_by(f64::total_cmp);
        let percentile = |fraction| profits[((profits.len() - 1) as f64 * fraction) as usize];
        let probability = |index: usize| counts[index] as f64 / self.iterations as f64;
        let outcomes: serde_json::Map<_, _> = OUTCOMES.into_iter().enumerate()
            .map(|(index, key)| (key.into(), json!({"count":counts[index],"probability":probability(index)}))).collect();
        let directions: Vec<_> = [
            (3, 0.05, "high", "reduce_hard_breach_probability", "reduce position size, loss-per-trade, or correlated exposure"),
            (6, 0.10, "high", "improve_consistency_probability", "cap profitable-session concentration and distribute the target across more sessions"),
            (5, 0.50, "medium", "improve_monthly_target_success_probability", "improve net expectancy or reduce fees/slippage before increasing risk"),
        ].into_iter().filter(|(index, threshold, ..)| probability(*index) > *threshold)
            .map(|(index, _, priority, objective, direction)| json!({"priority":priority,"objective":objective,
                "direction":direction,"probability":probability(index)})).collect();
        json!({"status":"completed","method":"trading_session_block_bootstrap_with_intraday_first_passage",
            "seed":self.seed,"iterationCount":self.iterations,"horizonSessions":self.horizon,"sampledSessionCount":blocks.len(),
            "outcomes":outcomes,"monthlyTargetSuccessProbability":probability(0),
            "profitDistribution":{"p05":percentile(0.05),"p50":percentile(0.50),"p95":percentile(0.95)},
            "optimizationDirections":directions,"lossMultiplier":multiplier})
    }

    fn run(&self) -> Value {
        if self.blocks.is_empty() {
            return json!({"status":"blocked","reason":"intraday day blocks are required","iterationCount":0,"outcomes":{}});
        }
        let mut baseline = self.scenario(1.0);
        let scenarios: Vec<_> = [
            ("baseline", 1.0),
            ("loss_stress_1_25x", 1.25),
            ("loss_stress_1_50x", 1.5),
        ].into_iter().map(|(name, multiplier)| {
            let result = if multiplier == 1.0 { baseline.clone() } else { self.scenario(multiplier) };
            json!({"scenarioId":name,"lossMultiplier":multiplier,
                "monthlyTargetSuccessProbability":result["monthlyTargetSuccessProbability"],"outcomes":result["outcomes"]})
        }).collect();
        baseline["scenarioResults"] = json!(scenarios);
        baseline
    }
}

pub(super) fn compare(spec: &Value, points: &[Point], initial: f64, iterations: usize, seed: i64) -> (Value, Value) {
    let rules = Rules::new(spec);
    let (evaluation, blocks) = analyze_path(&rules, points, initial);
    let computation = Bootstrap {
        blocks: &blocks, floor_rule: rules.floor(initial), initial,
        daily_loss: rules.daily_loss(),
        target: rules.rules("period_profit_objective").iter().filter_map(|rule| amount(rule)).find(|target| *target > 0.0),
        consistency: rules.rules("best_period_ratio").iter().find_map(|rule| number(&rule["params"]["maxRatio"])),
        iterations: iterations.max(1), seed, horizon: 20,
    };
    (evaluation, computation.run())
}

fn from_trade_events(trades: &[super::Trade<'_>], initial: f64) -> Vec<Point> {
    let mut trades: Vec<_> = trades.iter().collect();
    trades.sort_by_key(|trade| trade.fill.time);
    let mut cash = initial;
    let mut points = Vec::with_capacity(trades.len() * 3);
    for trade in trades {
        let row = &trade.row;
        let quantity = row["quantity"].as_f64().unwrap_or_default().abs();
        let point_value = row["pointValue"].as_f64().filter(|value| *value != 0.0).unwrap_or(1.0).abs();
        let mae = row["maePoints"].as_f64().unwrap_or_default();
        let commission = row["commission"].as_f64().unwrap_or_default().abs();
        let entry = Point::bar(trade.fill.time, cash);
        let exit = Point::bar(trade.exit.time, cash);
        points.push(entry);
        points.push(Point {
            time: entry.time + (exit.time - entry.time) / 2,
            equity: cash + mae * quantity * point_value - commission / 2.0,
        });
        cash += row["pnl"].as_f64().unwrap_or_default();
        points.push(Point { equity: cash, ..exit });
    }
    points
}

pub(super) fn backtest(input: &super::ReportInput, request: &Value) -> crate::Result<(Value, Value)> {
    let snapshot = &request["taskTemplateSnapshot"];
    if snapshot["category"] != "prop_firm" {
        return Ok((Value::Null, Value::Null));
    }
    let super::ReportReplay::SingleClock(replay) = &input.replay else {
        return Err(crate::invalid("missing prop-firm backtest replay"));
    };
    let path = replay.prop_path.as_ref().ok_or_else(|| crate::invalid("missing prop-firm backtest account path"))?;
    let risk = request["risk"]["spec"].as_object().map(|_| &request["risk"]["spec"]).unwrap_or(&snapshot["riskSpec"]);
    let (mut evaluation, monte_carlo) = report(risk, &path.points, input.spec.initial_cash, snapshot,
        &request["postRunAnalyses"]["monteCarlo"]);
    evaluation["runtimeTransitions"] = json!(path.transitions);
    Ok((evaluation, monte_carlo))
}

pub(super) fn simulation(trades: &[super::Trade<'_>], request: &Value, initial: f64) -> (Value, Value, Value) {
    let snapshot = &request["taskTemplateSnapshot"];
    if snapshot["category"] != "prop_firm" {
        return (Value::Null, Value::Null, Value::Null);
    }
    let (evaluation, monte_carlo) = report(&snapshot["riskSpec"], &from_trade_events(trades, initial),
        initial, snapshot, &request["postRunAnalyses"]["monteCarloStress"]);
    let optimization = json!({"objective":OBJECTIVE,
        "baselineMonthlyTargetSuccessProbability":monte_carlo["monthlyTargetSuccessProbability"],
        "candidateResults":[],"bestCandidate":null});
    (evaluation, monte_carlo, optimization)
}

fn report(risk: &Value, path: &[Point], initial: f64, snapshot: &Value, analysis: &Value) -> (Value, Value) {
    let iterations = snapshot["monteCarloDefaults"]["iterationCount"].as_i64().filter(|count| *count != 0).unwrap_or(10_000);
    let seed = analysis["seed"].as_i64().unwrap_or(20_260_613);
    compare(risk, path, initial, iterations.max(1) as usize, seed)
}
