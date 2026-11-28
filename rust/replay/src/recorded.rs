//! Native market-only prefix for the frozen BBE75 three-clock workflow.

use std::{
    collections::VecDeque,
    fs::{self, File},
    io::{self, BufReader, BufWriter, Seek, Write},
    path::Path,
};

use arrow_array::{Float64Array, Int32Array, Int64Array};
use arrow_ipc::reader::StreamReader;
use arrow_schema::DataType;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::{
    Result,
    indicators::{Ema, Macd, Rsi},
    invalid, json_line,
};

mod account;
mod ledger;
mod studio;

pub use studio::run as run_studio;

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
    end: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    ny_close_second: i32,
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

struct ReportInput {
    start: i64,
    end: i64,
    manifest_digest: String,
    workflow: serde_json::Value,
    facts: ledger::ReportFacts,
    decisions: Vec<Decision>,
    economics: Vec<u8>,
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
    bars: &[Bar],
) -> Option<f64> {
    let bar = bars[index];
    if index >= 4 {
        let center = bars[index - 2];
        let price = if high { center.high } else { center.low };
        if [0, 1, 3, 4].into_iter().all(|distance| {
            let neighbor = bars[index - distance];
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

fn signal_bars(bars: &[Bar], trend: &[Bar], trace: &mut impl Write) -> Result<Vec<SignalBar>> {
    let mut slow_ema = Ema::new(200);
    let mut trend = trend.iter().copied().peekable();
    let mut last_trend = None;
    let mut macd = Macd::new(12, 26, 9);
    let mut rsi = Rsi::new(14);
    let mut previous: Option<(f64, f64)> = None;
    let (mut high_pivots, mut low_pivots) = (VecDeque::new(), VecDeque::new());
    bars.iter()
        .enumerate()
        .map(|(index, bar)| {
            while let Some(row) = trend.next_if(|row| row.end <= bar.end) {
                let ema = slow_ema.update(row.close);
                let alignment = (row.close > ema, row.close < ema);
                json_line(trace, ("15m", row.end, ema, alignment.0, alignment.1))?;
                last_trend = Some(alignment);
            }
            let (line, signal) = macd.update(bar.close);
            let relative = rsi.update(bar.close);
            let cross_long = line > signal && previous.is_some_and(|(line, signal)| line <= signal);
            let cross_short =
                line < signal && previous.is_some_and(|(line, signal)| line >= signal);
            previous = Some((line, signal));
            let ceiling = pivot_reference(&mut high_pivots, true, index, bars);
            let floor = pivot_reference(&mut low_pivots, false, index, bars);
            let side = match (last_trend, relative) {
                (Some((true, _)), Some(value)) if cross_long && value > 50.0 => {
                    floor.map(|price| (Side::Long, price))
                }
                (Some((_, true)), Some(value)) if cross_short && value < 50.0 => {
                    ceiling.map(|price| (Side::Short, price))
                }
                _ => None,
            };
            let side = side.filter(|_| (34_500..=55_800).contains(&bar.ny_close_second));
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
            Ok(SignalBar { end: bar.end, side })
        })
        .collect()
}

fn read(path: &Path, fingerprint: &Fingerprint, width: i64, end: i64) -> Result<Vec<Bar>> {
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
        let prices = [1, 2, 3, 4].map(|column| {
            batch
                .column(column)
                .as_any()
                .downcast_ref::<Float64Array>()
                .unwrap()
        });
        for index in 0..batch.num_rows() {
            let t = time.value(index);
            let ny = clock.value(index);
            let [open, high, low, close] = prices.map(|col| col.value(index));
            if t % width != 0
                || previous.is_some_and(|p| p >= t)
                || previous.is_none() && t != fingerprint.start
                || !(0..86_400).contains(&ny)
                || ny % 60 != 0
                || [open, high, low, close]
                    .iter()
                    .any(|p| !p.is_finite() || *p <= 0.0 || p % 0.25 != 0.0)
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
                    end: t + width,
                    open,
                    high,
                    low,
                    close,
                    ny_close_second: ny,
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
    let trend = gather("15m", 900)?;
    fs::create_dir(output)?;
    let mut trace = BufWriter::new(File::create_new(output.join("features.jsonl"))?);
    let mut decisions = BufWriter::new(File::create_new(output.join("decisions.jsonl"))?);
    let signals = signal_bars(&signal, &trend, &mut trace)?;
    let mut cursor = signals.iter().peekable();
    let mut consumed = None;
    let mut economics = BufWriter::new(File::create_new(output.join("economics.jsonl"))?);
    let mut economics_bytes = Vec::new();
    let mut economics_sink: &mut dyn Write = if build_report {
        &mut economics_bytes
    } else {
        &mut economics
    };
    let mut decisions_for_report = Vec::new();
    let count = primary.iter().filter(|bar| bar.end - 60 >= start).count();
    let mut ledger = ledger::Ledger::new(&mut economics_sink, count);
    let mut last_scored = None;
    for row in primary {
        let time = row.end - 60;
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
            if let Some((side, structure_extreme)) = value.side.filter(|_| time >= start) {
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
        if time >= start {
            ledger.step(row, scored_signal)?;
            last_scored = Some(row);
        }
    }
    let facts = ledger.finish(last_scored.ok_or_else(|| invalid("empty scored window"))?)?;
    let mut facts_file = BufWriter::new(File::create_new(output.join("report-facts.json"))?);
    serde_json::to_writer(&mut facts_file, &facts)?;
    facts_file.flush()?;
    economics.write_all(&economics_bytes)?;
    economics.flush()?;
    trace.flush()?;
    decisions.flush()?;
    Ok(ReportInput {
        start,
        end,
        manifest_digest: format!("{:x}", Sha256::digest(manifest_bytes)),
        workflow: serde_json::from_slice(&workflow)?,
        facts,
        decisions: decisions_for_report,
        economics: economics_bytes,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bar(end: i64, high: f64, low: f64, close: f64) -> Bar {
        Bar {
            end,
            open: close,
            high,
            low,
            close,
            ny_close_second: 36_000,
        }
    }

    #[test]
    fn five_minute_bar_can_observe_exactly_closed_trend_but_not_later_trend() {
        let primary = [bar(300, 101.0, 98.0, 100.0), bar(600, 102.0, 99.0, 101.0)];
        let trend = [bar(600, 102.0, 99.0, 101.0), bar(900, 105.0, 100.0, 104.0)];
        let mut evidence = Vec::new();
        signal_bars(&primary, &trend, &mut evidence).unwrap();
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
        assert_eq!(pivot_reference(&mut pivots, true, 3, &bars), None);
        assert_eq!(pivot_reference(&mut pivots, true, 4, &bars), Some(105.0));
        assert_eq!(pivot_reference(&mut pivots, true, 5, &bars), None);
    }
}
