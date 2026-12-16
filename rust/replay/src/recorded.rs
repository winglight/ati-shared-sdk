//! Native market-only prefix for the frozen BBE75 three-clock workflow.

use std::{
    collections::{BTreeMap, VecDeque},
    fs::{self, File},
    io::{self, BufReader, BufWriter, Seek, Write},
    path::Path,
};

use arrow_array::{Float64Array, Int32Array, Int64Array};
use arrow_ipc::reader::StreamReader;
use arrow_schema::DataType;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::{
    Result,
    formula::{Scalar, ScalarFormula},
    indicators::{Ema, Macd, Rsi},
    invalid, json_line,
};

mod account;
mod ledger;
mod historical;
mod ml_projection;
mod portfolio;
#[cfg(unix)]
mod redis_bars;
mod single_clock;
mod studio;
#[cfg(feature = "studio-script")]
pub(crate) use single_clock::prepare_script_cache;
pub(crate) use studio::prop::{Point as PropPoint, grouped_equity as group_prop_equity};

pub use historical::{
    PLAN_VERSION as HISTORICAL_PLAN_VERSION, check as check_historical, run as run_historical,
};
pub(crate) use ml_projection::run as run_ml_projection;
pub(crate) use historical::{check_local_candidate_report, check_local_model, run_local_candidate_ledger, run_local_candidate_report, run_local_ml_replay};
pub use studio::run as run_studio;
pub use portfolio::{run as run_portfolio, run_stream as run_portfolio_stream};
#[cfg(unix)]
pub(crate) use redis_bars::run as run_historical_local_redis;
#[cfg(unix)]
pub(crate) use redis_bars::run_arrow as run_historical_arrow;
#[cfg(unix)]
pub(crate) use historical::source_order as historical_source_order;
pub use single_clock::{SignalTraceTask, run as run_single_clock_signals, run_studio as run_single_clock_studio};

const WORKFLOW: &str = "0debd437907feb8bcf549642778c98321a60cc5fb14287e433939f9789502a31";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Manifest {
    schema: String,
    symbol: String,
    provider: String,
    contract: String,
    workflow_sha256: String,
    sources: std::collections::BTreeMap<String, Fingerprint>,
    score_start: i64,
    end_exclusive: i64,
    smoke_start: i64,
    smoke_end: i64,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Fingerprint {
    sha256: String,
    row_count: usize,
    start: i64,
    end_exclusive: i64,
}

#[derive(Clone, Copy, Debug)]
struct Bar {
    start: i64,
    end: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    ny_close_second: i32,
    volume: f64,
    source_flags: u16,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
enum Side {
    Long,
    Short,
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "camelCase")]
struct Decision {
    time: i64,
    price: f64,
    side: Side,
    structure_extreme: f64,
}

struct ReportSpec {
    start: i64,
    end: i64,
    primary_bar_seconds: i64,
    run_id: String,
    initial_cash: f64,
    slippage_ticks: f64,
    quantity: f64,
    round_trip_fee: f64,
    stock_fees: Option<single_clock::stock_fee::StockFees>,
    crypto_market: Option<single_clock::crypto::Market>,
    point_value: f64,
    tick_size: f64,
    request: Option<Value>,
    request_identity: Option<Value>,
    backtest_metadata: Option<Value>,
    simulation_order_reference: Option<studio::simulation::OrderReference>,
    simulation_execution_calibration: Option<studio::asset_execution::Calibration>,
    model_report: Option<studio::ModelReport>,
    record_account: bool,
    trace_limit: usize,
    manifest_digest: String,
    workflow: serde_json::Value,
}

impl ReportSpec {
    fn annual_days(&self) -> f64 {
        if self.crypto_market.is_some() { 365.0 } else { 252.0 }
    }

    fn symbol(&self) -> &str {
        self.request.as_ref().and_then(|request| request["symbols"][0].as_str()).unwrap_or("MNQ")
    }
}

struct ReportInput {
    spec: ReportSpec,
    facts: ledger::ReportFacts,
    replay: ReportReplay,
    display: Option<Display>,
}

enum ReportReplay {
    MarketMomentum { decisions: Vec<Decision>, economics: std::path::PathBuf },
    SingleClock(studio::SingleClockReport),
}

const EXPLICIT_END: u16 = 1;
const CLOSED: u16 = 2;
const CLOSED_SNAKE_CASE: u16 = 4;
const CLOSED_PLAIN: u16 = 8;
const PREPARED_SOURCE: u16 = 16;
const COLUMNAR_SOURCE: u16 = 32;
const DATABENTO_TRADE_BARS: u16 = 128;
const CRYPTO_UTC: u16 = 256;
const HORIZONS: [usize; 4] = [1, 3, 6, 12];

struct Display {
    sampled: Vec<Bar>,
    window_ends: VecDeque<i64>,
    window_limit: usize,
    virtual_windows: bool,
    points: usize,
    window: Vec<Bar>,
    active: VecDeque<usize>,
    closes: BTreeMap<usize, [Option<f64>; 4]>,
    daily_window: BTreeMap<i64, Box<single_clock::daily_clock::Evidence>>,
    daily_sampled: BTreeMap<i64, Box<single_clock::daily_clock::Evidence>>,
    fields_window: BTreeMap<i64, serde_json::Map<String, Value>>,
    fields_sampled: BTreeMap<i64, serde_json::Map<String, Value>>,
}

impl Display {
    fn new(points: usize, ends: Vec<i64>) -> Self {
        Self {
            sampled: Vec::new(),
            window_limit: points.div_ceil(ends.len().max(1)).max(2),
            virtual_windows: !ends.is_empty(),
            window_ends: ends.into(),
            points,
            window: Vec::new(),
            active: VecDeque::new(),
            closes: BTreeMap::new(),
            daily_window: BTreeMap::new(),
            daily_sampled: BTreeMap::new(),
            fields_window: BTreeMap::new(),
            fields_sampled: BTreeMap::new(),
        }
    }

    fn flush_window(&mut self) {
        for index in sample_indices(self.window.len(), self.window_limit) {
            let bar = self.window[index];
            if let Some(evidence) = self.daily_window.remove(&bar.start) {
                self.daily_sampled.insert(bar.start, evidence);
            }
            if let Some(fields) = self.fields_window.remove(&bar.start) {
                self.fields_sampled.insert(bar.start, fields);
            }
            self.sampled.push(bar);
        }
        self.window.clear();
        self.daily_window.clear();
        self.fields_window.clear();
    }

    fn observe(&mut self, index: usize, bar: Bar, filled: bool) -> Result<()> {
        self.observe_with_evidence(index, bar, filled, None, None)
    }

    fn observe_with_evidence(&mut self, index: usize, bar: Bar, filled: bool,
                             evidence: Option<Box<single_clock::daily_clock::Evidence>>,
                             fields: Option<Box<serde_json::Map<String, Value>>>) -> Result<()> {
        if self.virtual_windows {
            while self.window_ends.front().is_some_and(|end| bar.start > *end) {
                self.flush_window();
                self.window_ends.pop_front();
            }
            if self.window_ends.is_empty() {
                return Err(invalid("RUST_STUDIO_CHART_WINDOW_MISMATCH"));
            }
        }
        self.window.push(bar);
        if let Some(evidence) = evidence {
            self.daily_window.insert(bar.start, evidence);
        }
        if let Some(fields) = fields {
            self.fields_window.insert(bar.start, *fields);
        }
        if self.virtual_windows {
            return Ok(());
        }
        for &entry in &self.active {
            if let Some(slot) = HORIZONS.iter().position(|&offset| index - entry == offset) {
                self.closes.get_mut(&entry).expect("active entry")[slot] = Some(bar.close);
            }
        }
        while self.active.front().is_some_and(|entry| index - entry >= HORIZONS[3]) {
            self.active.pop_front();
        }
        if filled {
            self.active.push_back(index);
            self.closes.insert(index, [None; 4]);
        }
        Ok(())
    }
}

fn sample_indices(total: usize, maximum: usize) -> impl Iterator<Item = usize> {
    let count = total.min(maximum);
    let step = if total <= maximum { 1.0 } else { (total - 1) as f64 / (maximum - 1) as f64 };
    (0..count).map(move |index| (index as f64 * step).round_ties_even() as usize)
}

#[derive(Clone, Copy)]
struct SignalBar {
    end: i64,
    side: Option<(Side, f64)>,
}

struct ConfirmedPivot {
    confirmed_index: usize,
    center_end: i64,
    price: f64,
}

fn pivot_reference(
    pivots: &mut VecDeque<ConfirmedPivot>,
    high: bool,
    index: usize,
    bars: &VecDeque<Bar>,
) -> Option<f64> {
    let bar = bars[0];
    if bars.len() == 5 {
        let center = bars[2];
        let price = if high { center.high } else { center.low };
        if [0, 1, 3, 4].into_iter().all(|distance| {
            let neighbor = bars[distance];
            if high {
                price > neighbor.high
            } else {
                price < neighbor.low
            }
        }) {
            pivots.push_back(ConfirmedPivot {
                confirmed_index: index,
                center_end: center.end,
                price,
            });
        }
    }
    while pivots.front().is_some_and(|pivot| {
        index - pivot.confirmed_index > 46 || bar.end - pivot.center_end > 14_400
    }) {
        pivots.pop_front();
    }
    pivots
        .iter()
        .rev()
        .find(|pivot| {
            if high {
                pivot.price > bar.close
            } else {
                pivot.price < bar.close
            }
        })
        .map(|pivot| pivot.price)
}

#[derive(Clone, Copy)]
struct Momentum {
    ema: u32,
    macd: [u32; 3],
    rsi: u32,
}

const BBE75: Momentum = Momentum { ema: 200, macd: [12, 26, 9], rsi: 14 };


#[derive(Clone, Copy)]
struct ExitPlan {
    reference_offset_ticks: f64,
    reward_risk: f64,
}

const BBE75_EXITS: ExitPlan = ExitPlan { reference_offset_ticks: 1.0, reward_risk: 1.5 };

const SIGNAL_INPUTS: [&str; 5] = ["input.clock", "input.cross", "input.pivot", "input.rsi", "input.trend"];

struct SignalConditions {
    long: ScalarFormula,
    short: ScalarFormula,
}

impl SignalConditions {
    fn evaluate(
        &self, bar: Bar, crossings: (bool, bool), pivots: (Option<f64>, Option<f64>),
        rsi: Option<f64>, trend: Option<(bool, bool)>,
    ) -> Result<Option<(Side, f64)>> {
        let seconds = bar.ny_close_second;
        let clock = format!("{:02}:{:02}:{:02}", seconds / 3600, seconds / 60 % 60, seconds % 60);
        let inputs = |crossed: bool, pivot: Option<f64>, trend: Option<bool>| {
            [Scalar::Text(&clock), Scalar::Bool(crossed), pivot.map_or(Scalar::Null, Scalar::Number),
             rsi.map_or(Scalar::Null, Scalar::Number), trend.map_or(Scalar::Null, Scalar::Bool)]
        };
        let long = self.long.evaluate(&inputs(crossings.0, pivots.0, trend.map(|trend| trend.0)))?.truth();
        let short = self.short.evaluate(&inputs(crossings.1, pivots.1, trend.map(|trend| trend.1)))?.truth();
        match (long, short) {
            (true, false) => Ok(Some((Side::Long,
                pivots.0.ok_or_else(|| invalid("historical long signal missing structural stop input"))?))),
            (false, true) => Ok(Some((Side::Short,
                pivots.1.ok_or_else(|| invalid("historical short signal missing structural stop input"))?))),
            (false, false) => Ok(None),
            (true, true) => Err(invalid("historical momentum signal produced both entry sides")),
        }
    }
}

#[derive(Clone, Copy)]
struct TrendFeature {
    end: i64,
    value: f64,
    rising: bool,
    falling: bool,
}

fn trend_features(bars: impl Iterator<Item = Result<Bar>>, length: u32) -> Result<Vec<TrendFeature>> {
    let mut ema = Ema::new(length);
    bars.map(|bar| {
        let row = bar?;
        let value = ema.update(row.close);
        Ok(TrendFeature { end: row.end, value, rising: row.close > value, falling: row.close < value })
    }).collect()
}

fn signal_bars(
    bars: impl Iterator<Item = Result<Bar>>, trend: &[TrendFeature], mut trace: Option<&mut dyn Write>,
    params: Momentum, conditions: Option<&SignalConditions>,
) -> Result<Vec<SignalBar>> {
    let mut trend = trend.iter().copied().peekable();
    let mut last_trend = None;
    let [fast, slow, smoothing] = params.macd;
    let mut macd = Macd::new(fast, slow, smoothing);
    let mut rsi = Rsi::new(params.rsi);
    let mut previous: Option<(f64, f64)> = None;
    let (mut high_pivots, mut low_pivots) = (VecDeque::new(), VecDeque::new());
    let mut recent = VecDeque::with_capacity(5);
    bars.enumerate().map(|(index, bar)| {
            let bar = bar?;
            if recent.len() == 5 {
                recent.pop_back();
            }
            recent.push_front(bar);
            while let Some(row) = trend.next_if(|row| row.end <= bar.end) {
                if let Some(trace) = &mut trace {
                    json_line(trace, ("15m", row.end, row.value, row.rising, row.falling))?;
                }
                last_trend = Some((row.rising, row.falling));
            }
            let (line, signal) = macd.update(bar.close);
            let relative = rsi.update(bar.close);
            let cross_long = line > signal && previous.is_some_and(|(line, signal)| line <= signal);
            let cross_short =
                line < signal && previous.is_some_and(|(line, signal)| line >= signal);
            previous = Some((line, signal));
            let ceiling = pivot_reference(&mut high_pivots, true, index, &recent);
            let floor = pivot_reference(&mut low_pivots, false, index, &recent);
            let side = if let Some(conditions) = conditions {
                conditions.evaluate(bar, (cross_long, cross_short), (floor, ceiling), relative, last_trend)?
            } else {
                let side = match (last_trend, relative) {
                    (Some((true, _)), Some(value)) if cross_long && value > 50.0 => {
                        floor.map(|price| (Side::Long, price))
                    }
                    (Some((_, true)), Some(value)) if cross_short && value < 50.0 => {
                        ceiling.map(|price| (Side::Short, price))
                    }
                    _ => None,
                };
                side.filter(|_| (34_500..=55_800).contains(&bar.ny_close_second))
            };
            if let Some(trace) = &mut trace {
                json_line(
                    trace,
                    (
                        "5m",
                        bar.end,
                        line,
                        signal,
                        relative,
                        cross_long,
                        cross_short,
                        floor,
                        ceiling,
                        side,
                    ),
                )?;
            }
            Ok(SignalBar { end: bar.end, side })
        })
        .collect()
}

fn read(path: &Path, fingerprint: &Fingerprint, width: i64, end: i64) -> Result<Vec<Bar>> {
    read_market_series(path, fingerprint, width, end, 0.25)
}

fn read_market_series(
    path: &Path, fingerprint: &Fingerprint, width: i64, end: i64, increment: f64,
) -> Result<Vec<Bar>> {
    let mut file = BufReader::new(File::open(path)?);
    let mut hasher = Sha256::new();
    io::copy(&mut file, &mut hasher)?;
    if format!("{:x}", hasher.finalize()) != fingerprint.sha256 {
        return Err(invalid("recorded source hash changed"));
    }
    file.rewind()?;
    let reader = StreamReader::try_new(file, None)?;
    let fields = [
        ("time", DataType::Int64),
        ("open", DataType::Float64),
        ("high", DataType::Float64),
        ("low", DataType::Float64),
        ("close", DataType::Float64),
        ("volume", DataType::Float64),
        ("nyCloseSecond", DataType::Int32),
    ];
    let schema = reader.schema();
    if schema.fields().len() != fields.len()
        || schema
            .fields()
            .iter()
            .zip(fields)
            .any(|(actual, expected)| {
                actual.name() != expected.0 || actual.data_type() != &expected.1
            })
    {
        return Err(invalid("unexpected recorded Arrow schema"));
    }
    let mut rows = Vec::new();
    let mut previous = None;
    let mut total = 0;
    for batch in reader {
        let batch = batch?;
        if batch.num_rows() == 0
            || batch.num_rows() > 8192
            || batch.columns().iter().any(|column| column.null_count() > 0)
        {
            return Err(invalid(
                "recorded Arrow batch violates the row or null limit",
            ));
        }
        let time = batch
            .column(0)
            .as_any()
            .downcast_ref::<Int64Array>()
            .unwrap();
        let clock = batch
            .column(6)
            .as_any()
            .downcast_ref::<Int32Array>()
            .unwrap();
        let prices = [1, 2, 3, 4, 5].map(|column| {
            batch
                .column(column)
                .as_any()
                .downcast_ref::<Float64Array>()
                .unwrap()
        });
        for index in 0..batch.num_rows() {
            let t = time.value(index);
            let ny = clock.value(index);
            let [open, high, low, close, volume] = prices.map(|col| col.value(index));
            if t % width != 0
                || previous.is_some_and(|p| p >= t)
                || previous.is_none() && t != fingerprint.start
                || !(0..86_400).contains(&ny)
                || ny % 60 != 0
                || !volume.is_finite()
                || volume < 0.0
                || [open, high, low, close].into_iter().any(|price| !valid_market_price(price, increment))
                || low > open.min(close)
                || open.max(close) > high
            {
                return Err(invalid(format!("invalid recorded bar at {t}")));
            }
            previous = Some(t);
            total += 1;
            if t.checked_add(width)
                .ok_or_else(|| invalid("overflowed close clock"))?
                <= end
            {
                rows.push(Bar {
                    start: t,
                    end: t + width,
                    open,
                    high,
                    low,
                    close,
                    ny_close_second: ny,
                    volume,
                    source_flags: EXPLICIT_END | CLOSED,
                });
            }
        }
    }
    if total != fingerprint.row_count
        || previous.and_then(|p| p.checked_add(width)) != Some(fingerprint.end_exclusive)
    {
        return Err(invalid("incomplete recorded source"));
    }
    Ok(rows)
}

fn valid_market_price(price: f64, increment: f64) -> bool {
    if !price.is_finite() || price <= 0.0 {
        return false;
    }
    if increment == 0.25 {
        return price % increment == 0.0;
    }
    let units = price / increment;
    units.is_finite() && (units - units.round()).abs() <= 1e-9
}

pub fn run(root: &Path, output: &Path, smoke: bool) -> Result<()> {
    execute(root, output, smoke, false).map(|_| ())
}

fn execute(root: &Path, output: &Path, smoke: bool, build_report: bool) -> Result<ReportInput> {
    let manifest_bytes = fs::read(root.join("manifest.json"))?;
    let manifest: Manifest = serde_json::from_slice(&manifest_bytes)?;
    let workflow = fs::read(root.join("workflow.json"))?;
    if manifest.schema != "ati-recorded-mtf-replay.v1"
        || manifest.symbol != "MNQ"
        || manifest.provider != "ibkr"
        || manifest.contract != "MNQM5"
        || manifest.workflow_sha256 != WORKFLOW
        || format!("{:x}", Sha256::digest(&workflow)) != WORKFLOW
        || manifest.sources.len() != 3
    {
        return Err(invalid("unsupported BBE75 input contract"));
    }
    let (start, end) = if smoke {
        (manifest.smoke_start, manifest.smoke_end)
    } else {
        (manifest.score_start, manifest.end_exclusive)
    };
    if end <= start || end > manifest.end_exclusive {
        return Err(invalid("invalid scored window"));
    }
    let gather = |kind: &str, step| {
        read(
            &root.join(format!("{kind}.arrow")),
            manifest
                .sources
                .get(kind)
                .ok_or_else(|| invalid(format!("missing recorded source {kind}")))?,
            step,
            end,
        )
    };
    let primary = gather("1m", 60)?;
    let signal = gather("5m", 300)?;
    let trend = trend_features(gather("15m", 900)?.into_iter().map(Ok), BBE75.ema)?;
    let count = primary.iter().filter(|bar| bar.start >= start).count();
    fs::create_dir(output)?;
    let signals = record_features(output, signal.into_iter().map(Ok), &trend, BBE75, None, true)?;
    replay_bars(
        output,
        ReportSpec {
            start, end, primary_bar_seconds: 60, run_id: "local-recorded-bbe75".into(), initial_cash: 100_000.0, slippage_ticks: 1.0,
            quantity: 1.0, round_trip_fee: ledger::FEE_PER_SIDE * 2.0, stock_fees: None,
            point_value: crate::plan::POINT_VALUE, tick_size: crate::plan::TICK_SIZE,
            request: None, request_identity: None, backtest_metadata: None, simulation_order_reference: None,
            simulation_execution_calibration: None, model_report: None, record_account: true, crypto_market: None,
            trace_limit: studio::trace::DEFAULT_LIMIT,
            manifest_digest: format!("{:x}", Sha256::digest(manifest_bytes)),
            workflow: serde_json::from_slice(&workflow)?,
        },
        primary.into_iter().map(Ok), &signals, Some(count), Some(count.div_ceil(5000)), build_report, None,
        BBE75_EXITS,
    )
}

fn record_features(
    output: &Path, signal: impl Iterator<Item = Result<Bar>>, trend: &[TrendFeature], params: Momentum,
    conditions: Option<&SignalConditions>, emit: bool,
) -> Result<Vec<SignalBar>> {
    if emit {
        let mut trace = BufWriter::new(File::create_new(output.join("features.jsonl"))?);
        let features = signal_bars(signal, trend, Some(&mut trace), params, conditions)?;
        trace.flush()?;
        Ok(features)
    } else {
        signal_bars(signal, trend, None, params, conditions)
    }
}

#[allow(clippy::too_many_arguments)]
fn replay_bars(
    output: &Path, spec: ReportSpec, primary: impl Iterator<Item = Result<Bar>>,
    signals: &[SignalBar], count: Option<usize>, stride: Option<usize>, build_report: bool,
    mut display: Option<Display>, exit_plan: ExitPlan,
) -> Result<ReportInput> {
    let mut decisions = BufWriter::new(File::create_new(output.join("decisions.jsonl"))?);
    let mut cursor = signals.iter().peekable();
    let mut consumed = None;
    let mut economics = BufWriter::new(File::create_new(output.join("economics.jsonl"))?);
    let mut decisions_for_report = Vec::new();
    let mut ledger = ledger::Ledger::new(&mut economics, count, stride, display.as_ref().map_or(5000, |chart| chart.points),
        &spec, exit_plan);
    let mut last_scored = None;
    let mut index = 0;
    for row in primary {
        let row = row?;
        let time = row.start;
        let mut latest = None;
        while let Some(next) = cursor.next_if(|next| next.end <= row.end) {
            latest = Some(next);
        }
        let mut scored_signal = None;
        if let Some(value) = latest {
            if consumed.is_some_and(|last| last >= value.end) {
                return Err(invalid("repeated secondary decision clock"));
            }
            consumed = Some(value.end);
            if let Some((side, structure_extreme)) = value.side.filter(|_| time >= spec.start) {
                scored_signal = Some((side, structure_extreme));
                let decision = Decision {
                    time,
                    price: row.close,
                    side,
                    structure_extreme,
                };
                json_line(&mut decisions, decision)?;
                if build_report {
                    decisions_for_report.push(decision);
                }
            }
        }
        if time >= spec.start {
            let filled = ledger.step(row, scored_signal)?;
            if let Some(display) = &mut display {
                display.observe(index, row, filled)?;
            }
            index += 1;
            last_scored = Some(row);
        }
    }
    if let Some(display) = &mut display {
        display.flush_window();
    }
    let facts = ledger.finish(last_scored.ok_or_else(|| invalid("empty scored window"))?)?;
    let mut facts_file = BufWriter::new(File::create_new(output.join("report-facts.json"))?);
    serde_json::to_writer(&mut facts_file, &facts)?;
    facts_file.flush()?;
    economics.flush()?;
    decisions.flush()?;
    Ok(ReportInput {
        spec,
        facts,
        replay: ReportReplay::MarketMomentum {
            decisions: decisions_for_report,
            economics: output.join("economics.jsonl"),
        },
        display,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bar(end: i64, high: f64, low: f64, close: f64) -> Bar {
        Bar {
            start: end - 60,
            end,
            open: close,
            high,
            low,
            close,
            ny_close_second: 36_000,
            volume: 0.0,
            source_flags: EXPLICIT_END | CLOSED,
        }
    }

    #[test]
    fn chart_sampling_keeps_endpoints_across_transport_batches() {
        let count = historical::MAX_BATCH + 137;
        let mut display = Display::new(500, Vec::new());
        for index in 0..count {
            display.observe(index, bar((index as i64 + 1) * 60, 101.0, 99.0, 100.0), false).unwrap();
        }
        display.flush_window();
        assert_eq!(display.sampled.len(), 500);
        assert_eq!(display.sampled.first().unwrap().start, 0);
        assert_eq!(display.sampled.last().unwrap().end, count as i64 * 60);
    }

    #[test]
    fn five_minute_bar_can_observe_exactly_closed_trend_but_not_later_trend() {
        let primary = [bar(300, 101.0, 98.0, 100.0), bar(600, 102.0, 99.0, 101.0)];
        let trend = [bar(600, 102.0, 99.0, 101.0), bar(900, 105.0, 100.0, 104.0)];
        let mut evidence = Vec::new();
        let trend = trend_features(trend.into_iter().map(Ok), BBE75.ema).unwrap();
        signal_bars(primary.into_iter().map(Ok), &trend, Some(&mut evidence), BBE75, None).unwrap();
        let kinds: Vec<_> = std::str::from_utf8(&evidence)
            .unwrap()
            .lines()
            .map(|line| {
                let row: serde_json::Value = serde_json::from_str(line).unwrap();
                (
                    row[0].as_str().unwrap().to_owned(),
                    row[1].as_i64().unwrap(),
                )
            })
            .collect();
        assert_eq!(
            kinds,
            [("5m".into(), 300), ("15m".into(), 600), ("5m".into(), 600)]
        );
    }

    #[test]
    fn pivot_waits_for_two_confirming_bars_and_expires_after_a_clock_gap() {
        let bars = [
            bar(300, 101.0, 99.0, 100.0),
            bar(600, 102.0, 98.0, 100.0),
            bar(900, 105.0, 95.0, 100.0),
            bar(1200, 101.0, 99.0, 100.0),
            bar(1500, 103.0, 97.0, 100.0),
            bar(15600, 102.0, 98.0, 100.0),
        ];
        let mut pivots = VecDeque::new();
        let recent = |end| bars[..=end].iter().rev().take(5).copied().collect();
        assert_eq!(pivot_reference(&mut pivots, true, 3, &recent(3)), None);
        assert_eq!(pivot_reference(&mut pivots, true, 4, &recent(4)), Some(105.0));
        assert_eq!(pivot_reference(&mut pivots, true, 5, &recent(5)), None);
    }
}
