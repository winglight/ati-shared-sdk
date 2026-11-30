use serde_json::{Value, json};

use super::{number, positive_or, random::Random};
use crate::recorded::{PropPoint, group_prop_equity};

const PATHS: [&str; 2] = ["standard", "consistency"];
const MODES: [&str; 2] = ["base", "responsible"];
const MONTHS: [usize; 7] = [1, 2, 4, 5, 6, 9, 12];

#[derive(Clone, Copy)]
struct Day {
    low: f64,
    pnl: f64,
}

#[derive(Clone, Copy)]
struct Program<'a> {
    horizon: usize,
    sessions_per_month: usize,
    api_monthly: f64,
    combine_target: f64,
    combine_consistency: f64,
    combine_loss: f64,
    funded_loss: f64,
    split: f64,
    minimum_payout: f64,
    balance_fraction: f64,
    config: &'a Value,
}

fn integer(value: &Value, default: usize) -> usize {
    (positive_or(value, default as f64) as i64).max(1) as usize
}

impl<'a> Program<'a> {
    fn new(config: &'a Value) -> Self {
        let combine = &config["combine"];
        let funded = &config["expressFunded"];
        Self {
            horizon: integer(&config["horizonSessions"], 252),
            sessions_per_month: integer(&config["sessionsPerMonth"], 21),
            api_monthly: positive_or(&config["projectXApiMonthly"], 0.0),
            combine_target: positive_or(&combine["profitTarget"], 3000.0),
            combine_consistency: positive_or(&combine["consistencyLimit"], 0.5),
            combine_loss: positive_or(&combine["maximumLossLimit"], 2000.0),
            funded_loss: positive_or(&funded["maximumLossLimit"], 2000.0),
            split: positive_or(&funded["profitSplit"], 0.9),
            minimum_payout: positive_or(&funded["minimumPayout"], 125.0),
            balance_fraction: positive_or(&funded["maximumBalanceFractionPerPayout"], 0.5),
            config,
        }
    }

    fn months(self, sessions: usize) -> usize {
        sessions.div_ceil(self.sessions_per_month).max(1)
    }

    fn combine(self, days: &[Day]) -> (usize, CombineStatus) {
        let (mut balance, mut best) = (0.0f64, 0.0f64);
        let mut floor = -self.combine_loss;
        for (index, day) in days.iter().enumerate() {
            if balance + day.low <= floor {
                return (index + 1, CombineStatus::Breached);
            }
            balance += day.pnl;
            floor = floor.max(balance - self.combine_loss).min(0.0);
            best = best.max(day.pnl);
            if balance >= self.combine_target && balance > 0.0 && best / balance <= self.combine_consistency {
                return (index + 1, CombineStatus::Passed);
            }
        }
        (self.horizon, CombineStatus::Incomplete)
    }

    fn funded(self, days: &[Day], start: usize, path_index: usize, responsible: bool) -> Funded {
        let path = &self.config["expressFunded"]["paths"][PATHS[path_index]];
        let cap_key = if responsible { "responsiblePayoutCap" } else { "basePayoutCap" };
        let payout_cap = positive_or(&path[cap_key], 0.0);
        let winning_minimum = positive_or(&path["winningDayMinimum"], 150.0);
        let winning_required = integer(&path["winningDayCount"], 5);
        let consistency_days = integer(&path["minimumTradingDays"], 3);
        let consistency_limit = positive_or(&path["consistencyLimit"], 0.4);
        let (mut balance, mut floor) = (0.0f64, -self.funded_loss);
        let mut cycle = Cycle::default();
        let mut result = Funded { active_days: start, ..Funded::default() };
        for (index, day) in days.iter().enumerate().skip(start) {
            result.active_days = index + 1;
            if balance + day.low <= floor {
                result.breached = true;
                break;
            }
            balance += day.pnl;
            floor = floor.max(balance - self.funded_loss).min(0.0);
            cycle.days += 1;
            cycle.wins += usize::from(day.pnl >= winning_minimum);
            cycle.net += day.pnl;
            cycle.best = cycle.best.max(day.pnl);
            let eligible = if path_index == 0 {
                cycle.wins >= winning_required
            } else {
                cycle.days >= consistency_days && cycle.net > 0.0 && cycle.best / cycle.net <= consistency_limit
            };
            let gross = (balance.max(0.0) * self.balance_fraction).min(payout_cap);
            if eligible && gross >= self.minimum_payout {
                result.payouts.push((index + 1, gross * self.split));
                balance -= gross;
                floor = 0.0;
                cycle = Cycle::default();
            }
        }
        result
    }
}

#[derive(Default)]
struct Cycle { days: usize, wins: usize, net: f64, best: f64 }

#[derive(Clone, Copy, PartialEq, Eq)]
enum CombineStatus { Passed, Breached, Incomplete }

#[derive(Default)]
struct Funded {
    active_days: usize,
    payouts: Vec<(usize, f64)>,
    breached: bool,
}

impl Funded {
    fn total_payout(&self) -> f64 {
        self.payouts.iter().map(|(_, amount)| amount).sum()
    }
}

struct Attempt {
    status: CombineStatus,
    day: usize,
    funded: [Funded; 2],
}

fn sample_days(equity: &[Value], initial: f64) -> Vec<[Day; 2]> {
    let points: Vec<_> = equity.iter().filter_map(PropPoint::from_value).collect();
    let mut previous = initial;
    let mut days = Vec::new();
    for marks in group_prop_equity(&points) {
        let deltas = marks.iter().map(|mark| mark - previous);
        let low = deltas.clone().fold(f64::INFINITY, f64::min);
        let ending = *marks.last().expect("observed session");
        let base = Day { low, pnl: ending - previous };
        // Once an observed equity point reaches the DLL, trading stops for the session.
        let responsible = if low <= -1000.0 { Day { low: -1000.0, pnl: -1000.0 } } else { base };
        days.push([base, responsible]);
        previous = ending;
    }
    days
}

fn quantile(values: impl IntoIterator<Item = f64>, fraction: f64, total: Option<usize>) -> Option<f64> {
    let mut values: Vec<_> = values.into_iter().collect();
    values.sort_by(f64::total_cmp);
    let size = total.unwrap_or(values.len());
    let rank = (size.checked_sub(1)? as f64 * fraction) as usize;
    values.get(rank).copied()
}

fn likelihood(count: usize, iterations: usize) -> f64 {
    if iterations == 0 { 0.0 } else { count as f64 / iterations as f64 }
}

fn summarize(attempts: &[Attempt], horizon_months: f64) -> Value {
    let n = attempts.len();
    let pass: Vec<_> = attempts.iter().filter(|attempt| attempt.status == CombineStatus::Passed).collect();
    let pass_probability = likelihood(pass.len(), n);
    let breaches = attempts.iter().filter(|attempt| attempt.status == CombineStatus::Breached).count();
    let pass_times = || pass.iter().map(|attempt| attempt.day as f64);
    let pass_within = |day| likelihood(pass.iter().filter(|attempt| attempt.day <= day).count(), n);
    let combine = json!({"passProbability":pass_probability,"breachProbability":likelihood(breaches,n),
        "p50SessionsToPassConditional":quantile(pass_times(),0.50,None),"p90SessionsToPassConditional":quantile(pass_times(),0.90,None),
        "p50SessionsToPassEndToEnd":quantile(pass_times(),0.50,Some(n)),"p90SessionsToPassEndToEnd":quantile(pass_times(),0.90,Some(n)),
        "passProbabilityWithin30Sessions":pass_within(30),"passProbabilityWithin60Sessions":pass_within(60),
        "passProbabilityWithin90Sessions":pass_within(90),"passProbabilityWithinHorizon":pass_probability});
    let paths: serde_json::Map<_, _> = PATHS.iter().enumerate().map(|(index, path)| {
        let first_payout = || pass.iter().filter_map(|attempt| {
            attempt.funded[index].payouts.first().map(|(day, _)| (*day, *day - attempt.day))
        });
        let first_days = || first_payout().map(|(day, _)| day as f64);
        let first_funded = || first_payout().map(|(_, day)| day as f64);
        let count = first_payout().count();
        let payout = pass.iter().map(|attempt| attempt.funded[index].total_payout()).sum::<f64>() / n as f64;
        let breached = pass.iter().filter(|attempt| attempt.funded[index].breached).count();
        ((*path).into(), json!({
            "firstPayoutProbabilityEndToEnd":likelihood(count,n),"firstPayoutProbabilityConditionalOnCombine":likelihood(count,pass.len()),
            "p50SessionsFromPurchaseToFirstPayoutConditional":quantile(first_days(),0.50,None),
            "p90SessionsFromPurchaseToFirstPayoutConditional":quantile(first_days(),0.90,None),
            "p50SessionsFromPurchaseToFirstPayoutEndToEnd":quantile(first_days(),0.50,Some(n)),
            "p90SessionsFromPurchaseToFirstPayoutEndToEnd":quantile(first_days(),0.90,Some(n)),
            "p50SessionsFromXfaToFirstPayoutConditional":quantile(first_funded(),0.50,None),
            "p90SessionsFromXfaToFirstPayoutConditional":quantile(first_funded(),0.90,None),
            "expectedTraderNetPayoutHorizon":payout,"averageMonthlyTraderNetPayout":payout/horizon_months,
            "fundedBreachProbabilityConditionalOnCombine":likelihood(breached,pass.len())}))
    }).collect();
    json!({"combine":combine,"payoutPaths":paths})
}

fn payout_until(attempts: &[Attempt], path: usize, cutoff: usize) -> f64 {
    attempts.iter().flat_map(|attempt| &attempt.funded[path].payouts)
        .filter(|(day, _)| *day <= cutoff).map(|(_, amount)| amount).sum::<f64>() / attempts.len() as f64
}

fn time_buckets(attempts: &[Attempt], program: Program<'_>) -> Vec<Value> {
    MONTHS.iter().map(|month| {
        let cutoff = (month * program.sessions_per_month).min(program.horizon);
        let passed = attempts.iter().filter(|attempt| attempt.status == CombineStatus::Passed && attempt.day <= cutoff).count();
        let payout_paths: serde_json::Map<_, _> = PATHS.iter().enumerate().map(|(index, path)| {
            let paid = attempts.iter().filter(|attempt| attempt.funded[index].payouts.first().is_some_and(|(day, _)| *day <= cutoff)).count();
            ((*path).into(), json!({"firstPayoutProbabilityEndToEnd":likelihood(paid,attempts.len()),
                "expectedTraderNetPayoutToDate":payout_until(attempts,index,cutoff)}))
        }).collect();
        json!({"months":month,"tradingSessions":cutoff,"combinePassProbability":likelihood(passed,attempts.len()),
            "payoutPaths":payout_paths,"plans":{}})
    }).collect()
}

struct Pricing {
    monthly: f64,
    activation: f64,
}

impl Pricing {
    fn economics(&self, attempts: &[Attempt], path: usize, program: Program<'_>) -> Value {
        let n = attempts.len() as f64;
        let subscriptions = attempts.iter().map(|attempt| program.months(attempt.day)).sum::<usize>() as f64 / n;
        let api_months = attempts.iter().map(|attempt| program.months(attempt.funded[path].active_days)).sum::<usize>() as f64 / n;
        let activations = attempts.iter().filter(|attempt| attempt.status == CombineStatus::Passed).count() as f64 / n;
        let expected_cost = subscriptions * self.monthly + activations * self.activation + api_months * program.api_monthly;
        let payout = attempts.iter().map(|attempt| attempt.funded[path].total_payout()).sum::<f64>() / n;
        let net = payout - expected_cost;
        let cash = || attempts.iter().map(|attempt| {
            let active = attempt.funded[path].active_days;
            let fees = program.months(attempt.day) as f64 * self.monthly
                + if attempt.status == CombineStatus::Passed { self.activation } else { 0.0 }
                + program.months(active) as f64 * program.api_monthly;
            attempt.funded[path].total_payout() - fees
        });
        let roi = (expected_cost > 0.0).then(|| net / expected_cost);
        json!({"expectedProgramCost":expected_cost,"expectedCombineSubscriptionMonths":subscriptions,
            "expectedApiSubscriptionMonths":api_months,"projectXApiMonthly":program.api_monthly,"expectedTraderNetPayout":payout,
            "expectedNetProfit":net,"medianInitialPurchaserNetCashOutcome":quantile(cash(),0.50,None),
            "probabilityOfPositiveNetCashOutcome":likelihood(cash().filter(|value|*value>0.0).count(),attempts.len()),
            "expectedNetReturnOnModeledFees":roi,"expectedPayoutToModeledFeesMultiple":(expected_cost>0.0).then(||payout/expected_cost),
            "roi":roi})
    }

    fn bucket(&self, attempts: &[Attempt], program: Program<'_>, month: usize, cutoff: usize) -> Value {
        let n = attempts.len() as f64;
        let subscriptions = attempts.iter().map(|attempt| program.months(attempt.day).min(month) as f64 * self.monthly).sum::<f64>() / n;
        let activations = attempts.iter().filter(|attempt| attempt.status == CombineStatus::Passed && attempt.day <= cutoff).count() as f64
            * self.activation / n;
        let paths: serde_json::Map<_, _> = PATHS.iter().enumerate().map(|(index, path)| {
            let api_cost = attempts.iter().map(|attempt| program.months(attempt.funded[index].active_days).min(month) as f64
                * program.api_monthly).sum::<f64>() / n;
            let cost = subscriptions + activations + api_cost;
            let payout = payout_until(attempts,index,cutoff);
            let net = payout-cost;
            let roi = (cost > 0.0).then(|| net/cost);
            ((*path).into(), json!({"expectedCostToDate":cost,"expectedCostStructure":{
                "combineSubscriptions":subscriptions,"activationFees":activations,"projectXApi":api_cost},
                "expectedTraderNetPayoutToDate":payout,"expectedNetProfitToDate":net,
                "expectedNetReturnOnModeledFeesToDate":roi,"roiToDate":roi}))
        }).collect();
        let monthly = month as f64 * self.monthly;
        let api = month as f64 * program.api_monthly;
        json!({"costIfCombinePassesInThisMonth":{"combineSubscriptions":monthly,"activationFee":self.activation,
            "projectXApi":api,"total":monthly+self.activation+api},"paths":paths})
    }
}

pub(super) fn evaluate(equity: &[Value], initial: f64, config: &Value, iterations: usize, seed: i128, report_seed: &Value) -> Value {
    let days = sample_days(equity, initial);
    if days.is_empty() {
        return json!({"status":"blocked","reason":"intraday day blocks are required"});
    }
    if config["schemaVersion"] != "topstep.lifecycle.v1" {
        return json!({"status":"blocked","reason":"a supported Topstep lifecycle program snapshot is required"});
    }
    let program = Program::new(config);
    let iterations = iterations.max(1);
    let mut rng = Random::seeded(seed);
    let mut attempts: [Vec<Attempt>; 2] = std::array::from_fn(|_|Vec::with_capacity(iterations));
    let mut samples: [Vec<Day>; 2] = std::array::from_fn(|_|Vec::with_capacity(program.horizon));
    for _ in 0..iterations {
        samples.iter_mut().for_each(Vec::clear);
        for _ in 0..program.horizon {
            let day = days[rng.index(days.len())];
            for (mode, sampled) in samples.iter_mut().enumerate() { sampled.push(day[mode]); }
        }
        for (mode, sampled) in samples.iter().enumerate() {
            let (day, status) = program.combine(sampled);
            let funded = std::array::from_fn(|path| {
                if status == CombineStatus::Passed { program.funded(sampled, day, path, mode==1) }
                else { Funded {active_days:day,..Funded::default()} }
            });
            attempts[mode].push(Attempt {status,day,funded});
        }
    }
    let horizon_months = program.horizon as f64 / program.sessions_per_month as f64;
    let summaries: serde_json::Map<_, _> = MODES.into_iter().enumerate()
        .map(|(mode,key)|(key.into(),summarize(&attempts[mode],horizon_months))).collect();
    let mut buckets = time_buckets(&attempts[0],program);
    let mut economics = serde_json::Map::new();
    let mut preferred: Option<(f64,f64,&str,&str,usize)> = None;
    for (plan, values) in config["purchasePlans"].as_object().into_iter().flatten().filter(|(_,value)|value.is_object()) {
        let mode = usize::from(number(&values["dailyLossLimit"]).is_some_and(|amount|amount!=0.0));
        let attempts = &attempts[mode];
        let pricing = Pricing {monthly:positive_or(&values["monthlyFee"],0.0),activation:positive_or(&values["activationFee"],0.0)};
        let mut paths = serde_json::Map::new();
        for (index,path) in PATHS.into_iter().enumerate() {
            let summary = pricing.economics(attempts,index,program);
            let candidate = (number(&summary["expectedNetProfit"]).unwrap_or_default(),
                number(&summary["medianInitialPurchaserNetCashOutcome"]).unwrap_or_default(),plan.as_str(),path,mode);
            if preferred.is_none_or(|best|candidate>best) { preferred=Some(candidate); }
            paths.insert(path.into(),summary);
        }
        economics.insert(plan.clone(),json!({"mode":MODES[mode],"paths":paths}));
        for (month,bucket) in MONTHS.into_iter().zip(&mut buckets) {
            let cutoff = (month * program.sessions_per_month).min(program.horizon);
            bucket["plans"][plan.as_str()] = pricing.bucket(attempts,program,month,cutoff);
        }
    }
    let (best_net,median,plan,path,mode) = preferred.unwrap_or((0.0,0.0,"none","none",0));
    let choice = &summaries[MODES[mode]];
    json!({"status":"completed","schemaVersion":"topstep.lifecycle.result.v1",
        "method":"trading_session_block_bootstrap_with_intraday_first_passage_and_payout_cycles","seed":report_seed,
        "iterationCount":iterations,"horizonSessions":program.horizon,"horizonMonths":horizon_months,"sampledSessionCount":days.len(),
        "profileSnapshot":config,"combine":choice["combine"],"payoutPaths":choice["payoutPaths"],
        "scenarioResults":summaries,"economics":economics,"timeBuckets":buckets,
        "recommendation":{"worthIt":best_net>0.0 && median>0.0,"preferredPurchasePlan":plan,"preferredPayoutPath":path,
            "expectedNetProfit":best_net,"medianInitialPurchaserNetCashOutcome":median,
            "basis":"highest expected net profit candidate, with a positive median all-purchaser net cash outcome required for a positive investment conclusion"},
        "definitions":{
            "roi":"legacy alias of expectedNetReturnOnModeledFees; this is not return on trading capital",
            "expectedNetReturnOnModeledFees":"(expected trader-net payouts - expected program and ProjectX API costs) / expected modeled fees",
            "medianInitialPurchaserNetCashOutcome":"median of payout minus modeled fees across every initial purchase path, including paths with no payout",
            "conditionalTiming":"fields ending in Conditional use only paths that reached the named milestone",
            "endToEndTiming":"fields ending in EndToEnd include every initial purchase; null means the percentile did not reach the milestone within the horizon",
            "probabilityScope":"one purchase attempt, no paid resets, within the configured horizon",
            "payoutTiming":"payout requested at first eligibility and after each eligibility reset",
            "session":"one Topstep trading session/day, grouped in America/Chicago with the session reopening at 17:00",
            "month":format!("{} trading sessions for Monte Carlo time buckets; billing costs use one monthly charge per bucket month",program.sessions_per_month)},
        "limitations":[
            "Historical session blocks are sampled with replacement and do not predict future market regimes.",
            "Taxes, resets, slippage beyond the source backtest, account stacking, Live Funded transition, and provider discretion are excluded.",
            "A Daily Loss Limit is modeled as a same-session lock at the first observed path point at or below the limit."]})
}
