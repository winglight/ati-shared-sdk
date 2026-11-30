use serde_json::{Value, json};

use super::{Input, number, positive_or};
use super::{mean::Means, random::Random};

pub(super) fn ordered(values: &mut Vec<f64>) {
    values.retain(|value| value.is_finite());
    values.sort_by(f64::total_cmp);
}

pub(super) fn quantile(values: &[f64], probability: f64) -> f64 {
    if values.is_empty() { return 0.0; }
    let rank = (values.len() - 1) as f64 * probability;
    let lower = rank.floor() as usize;
    let upper = rank.ceil() as usize;
    let weight = rank - lower as f64;
    values[lower] * (1.0 - weight) + values[upper] * weight
}

fn percentile(values: &[f64], observed: f64) -> f64 {
    if values.is_empty() { return 0.0; }
    values.partition_point(|value| *value <= observed) as f64 / values.len() as f64
}

fn drawdown(values: impl IntoIterator<Item = f64>, initial: f64) -> f64 {
    let (mut equity, mut peak, mut maximum) = (initial, initial, 0.0f64);
    for pnl in values {
        equity += pnl;
        peak = peak.max(equity);
        maximum = maximum.max((peak - equity) / peak);
    }
    maximum
}

pub(super) struct Paths {
    pub(super) reliability: Value,
    pub(super) drawdowns: Value,
    pub(super) ruin: Value,
    pub(super) regime: Value,
}

impl Paths {
    pub(super) fn evaluate(input: &Input, pnls: &[f64], cash: f64) -> crate::Result<Self> {
        let mut random = Random::seeded(input.seed);
        let count = pnls.len();
        let iterations = input.iteration_count;
        let mut permutation = Vec::with_capacity(count);
        let mut returns = Vec::with_capacity(count);
        let mut indices = Vec::with_capacity(count);
        let means = Means::new(pnls.to_vec());
        let return_means = Means::new(pnls.iter().map(|pnl| pnl / cash).collect());
        let mut totals = Vec::with_capacity(iterations);
        let mut maxima = Vec::with_capacity(iterations);
        let mut expectancies = Vec::with_capacity(iterations);
        let mut sharpes = Vec::with_capacity(iterations);
        let mut profit_factors = Vec::with_capacity(iterations);
        for _ in 0..iterations {
            permutation.clear();
            permutation.extend_from_slice(pnls);
            random.shuffle(&mut permutation);
            maxima.push(drawdown(permutation.iter().copied(), cash));
            returns.clear();
            indices.clear();
            let (mut total, mut wins, mut losses) = (0.0, 0.0, 0.0f64);
            for _ in 0..count {
                let index = random.index(count);
                indices.push(index);
                let pnl = pnls[index];
                total += pnl;
                wins += pnl.max(0.0);
                losses += (-pnl).max(0.0);
                returns.push(pnl / cash);
            }
            let mean = return_means.mean(&indices);
            let std = (returns.iter().map(|value| (value - mean).powi(2)).sum::<f64>() / (count - 1) as f64).sqrt();
            totals.push(total);
            expectancies.push(means.mean(&indices));
            sharpes.push(if std > 1e-12 { mean / std * 252.0f64.sqrt() } else { 0.0 });
            profit_factors.push(if losses <= 1e-12 { wins } else { wins / losses });
        }
        for values in [&mut totals, &mut maxima, &mut expectancies, &mut sharpes, &mut profit_factors] {
            ordered(values);
        }
        let ci = |values: &[f64]| [quantile(values, 0.05), quantile(values, 0.95)];
        let observed = percentile(&totals, pnls.iter().sum());
        let luck = if observed >= 0.9 { "strong_tailwind" } else if observed >= 0.75 { "moderate_tailwind" }
            else if observed <= 0.1 { "strong_headwind" } else if observed <= 0.25 { "moderate_headwind" } else { "typical_path" };
        let actual_drawdown = drawdown(pnls.iter().copied(), cash);
        Ok(Self {
            reliability: json!({"expectancyCi":ci(&expectancies),"sharpeCi":ci(&sharpes),"profitFactorCi":ci(&profit_factors),
                "originalPnlPercentile":observed,"luckAssessment":luck}),
            drawdowns: json!({"originalMaxDrawdownPct":actual_drawdown,"originalMaxDrawdownPercentile":percentile(&maxima,actual_drawdown),
                "p50MaxDrawdownPct":quantile(&maxima,0.5),"p90MaxDrawdownPct":quantile(&maxima,0.9),
                "p95MaxDrawdownPct":quantile(&maxima,0.95),"p99MaxDrawdownPct":quantile(&maxima,0.99)}),
            ruin: ruin(input, pnls, cash, &mut random)?,
            regime: regime(input, cash),
        })
    }
}

fn ruin(input: &Input, pnls: &[f64], initial: f64, random: &mut Random) -> crate::Result<Value> {
    let quantity = if input.current_quantity == 0.0 { 1.0 } else { input.current_quantity.max(1e-9) };
    let mut grid: Vec<f64> = input.sizing["candidateQuantities"].as_array().into_iter().flatten()
        .filter_map(number).filter(|quantity| *quantity > 0.0).collect();
    if grid.is_empty() {
        grid.extend([0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0].map(|multiplier| {
            let value = quantity * multiplier;
            if quantity >= 1.0 && quantity.fract() == 0.0 { value.round_ties_even().max(1.0) } else { value.max(1e-9) }
        }));
    }
    ordered(&mut grid);
    grid.dedup();
    if grid.len() > 64 { return Err(crate::invalid("positionSizing.candidateQuantities supports at most 64 unique positive values")); }
    let max_drawdown = positive_or(&input.sizing["maxDrawdownPct"], positive_or(&input.constraints["maxP95DrawdownPct"], 0.2));
    let minimum_equity = initial * positive_or(&input.sizing["ruinEquityPct"], 0.5);
    let acceptable = positive_or(&input.constraints["maxRuinProbability"], 0.01);
    let mut candidates = Vec::with_capacity(grid.len());
    let mut sample = Vec::with_capacity(pnls.len());
    for candidate in grid {
        let scale = candidate / quantity;
        let mut failures = 0;
        for _ in 0..input.iteration_count {
            sample.clear();
            sample.extend((0..pnls.len()).map(|_| pnls[random.index(pnls.len())] * scale));
            if initial + sample.iter().sum::<f64>() <= minimum_equity
                || drawdown(sample.iter().copied(), initial) > max_drawdown {
                failures += 1;
            }
        }
        candidates.push((candidate, failures as f64 / input.iteration_count as f64));
    }
    let current = candidates.iter().min_by(|a, b| (a.0 - quantity).abs().total_cmp(&(b.0 - quantity).abs()))
        .expect("sizing grid must include a candidate").1;
    let &(recommendation, probability) = candidates.iter().rev().find(|(_, risk)| *risk <= acceptable)
        .unwrap_or_else(|| candidates.iter().min_by(|a, b| a.1.total_cmp(&b.1)).expect("sizing candidates"));
    Ok(json!({"currentQuantity":quantity,"currentRuinProbability":current,"recommendedQuantity":recommendation,
        "recommendedRuinProbability":probability,"quantityCandidates":candidates.into_iter().map(|(quantity,risk)|
            json!({"quantity":quantity,"ruinProbability":risk})).collect::<Vec<_>>() }))
}

fn regime(input: &Input, cash: f64) -> Value {
    if !input.methods.is_empty() && !input.methods.iter().any(|method| method == "daily_block_bootstrap") {
        return json!({"status":"not_evaluated","reason":"daily_block_bootstrap was not selected in methods."});
    }
    let sample: Vec<_> = input.daily_pnl.iter().filter_map(|row| {
        number(row.get("pnl").or_else(|| row.get("value")).unwrap_or(&row["dailyPnl"]))
    }).collect();
    let count = sample.len();
    if count < 5 {
        return json!({"status":"insufficient_daily_sample","dayCount":count,
            "warnings":["Daily block bootstrap requires at least 5 daily PnL observations."]});
    }
    let block = number(&input.constraints["dailyBlockLength"]).map_or_else(
        || (count as f64).sqrt().round_ties_even().clamp(2.0, 10.0), |length| length.trunc()).clamp(2.0, count as f64) as usize;
    let mut random = Random::seeded(input.seed + 7919);
    let mut totals = Vec::with_capacity(input.iteration_count);
    let mut maxima = Vec::with_capacity(input.iteration_count);
    let mut replay = Vec::with_capacity(count);
    for _ in 0..input.iteration_count {
        replay.clear();
        while replay.len() < count {
            let start = random.index(count);
            replay.extend((0..block.min(count - replay.len())).map(|offset| sample[(start + offset) % count]));
        }
        totals.push(replay.iter().sum());
        maxima.push(drawdown(replay.iter().copied(), cash));
    }
    ordered(&mut totals);
    ordered(&mut maxima);
    let total = [quantile(&totals, 0.05), quantile(&totals, 0.95)];
    let loss = percentile(&totals, 0.0);
    let downside = quantile(&maxima, 0.95);
    let fragile = total[0] <= 0.0 || loss > 0.25 || downside > positive_or(&input.constraints["maxP95DrawdownPct"], 0.2);
    json!({"status":if fragile {"fragile"} else {"resilient"},"method":"circular_moving_block_bootstrap","dayCount":count,
        "blockLength":block,"iterations":input.iteration_count,"observedTotalPnl":sample.iter().sum::<f64>(),
        "totalPnlCi":total,"lossProbability":loss,"p95MaxDrawdownPct":downside})
}
