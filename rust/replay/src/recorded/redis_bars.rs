//! Native transport for the SDK reader's frozen, content-addressed Redis payloads.

use std::{
    collections::VecDeque, fs::File, io::{self, BufRead, BufReader, Cursor, Read, Write},
    os::unix::net::UnixStream, path::{Path, PathBuf}, time::Duration,
};

use arrow_array::{Array, BooleanArray, Float64Array, LargeStringArray, RecordBatch, StringArray, cast::AsArray, types::{Float32Type, Float64Type, Int8Type, Int16Type,
    Int32Type, Int64Type, TimestampMicrosecondType, TimestampMillisecondType, TimestampNanosecondType,
    TimestampSecondType, UInt8Type, UInt16Type, UInt32Type, UInt64Type}};
use arrow_ipc::reader::StreamReader;
use arrow_schema::{DataType, TimeUnit};
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::{Result, invalid};
use super::{CLOSED, CLOSED_PLAIN, CLOSED_SNAKE_CASE, COLUMNAR_SOURCE, DATABENTO_TRADE_BARS, EXPLICIT_END, portfolio,
    historical::{self, BAR_BYTES, CHART_FIELDS, MAX_BATCH, MAX_CHART_FIELDS_BYTES, MAX_ROWS}, single_clock::timeframe_width};

const MAX_PAYLOAD: usize = 8 * 1024 * 1024;
const MGET_BATCH: usize = 4;
const KEY_PREFIX: &str = "cloud:studio-md:query:payload:";
const READ_SEMANTICS: &str = "market-bars-read.v2";
const OHLCV_FIELDS: [&str; 6] = ["timestamp", "open", "high", "low", "close", "volume"];
const TRADE_BARS_FIELD: &str = "databentoTradeBars";
const TRADE_BARS_VERSION: &str = "databento_glbx_ohlcv_1m.trade_only.v1";
const CLOCK_FIELDS: [&str; 11] = ["end", "availableAt", "available_at", "is_closed", "isClosed", "closed",
    "availableAtSource", "availabilityDerivation", "aggregationBoundary", "barTimeSemantics", "sourceDailyPolicy"];

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Job {
    schema: String,
    task: Value,
    sources: Vec<Source>,
    ttl_seconds: u64,
    trace_limit: Option<usize>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Source {
    symbol: String,
    timeframe: String,
    start: i64,
    end: i64,
    new_york_offsets: Vec<(i64, i32)>,
    chunks: Vec<Chunk>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ArrowRead {
    sources: Vec<Source>,
    redis_socket: Option<PathBuf>,
    ttl_seconds: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Chunk {
    key: String,
    checksum: String,
    rows: usize,
    first: i64,
    last: i64,
}

pub(crate) fn run(job: &Path, socket: &Path, output: &Path) -> Result<()> {
    let Job { schema, task, sources, ttl_seconds, trace_limit } = serde_json::from_reader(BufReader::new(File::open(job)?))?;
    let trace_limit = trace_limit.unwrap_or(super::studio::trace::DEFAULT_LIMIT);
    if schema != "ati-studio-redis-bars.v1" || !(86_400..=31_536_000).contains(&ttl_seconds)
        || !(super::studio::trace::DEFAULT_LIMIT..=10_000).contains(&trace_limit) {
        return Err(invalid("invalid frozen Studio Redis job"));
    }
    let is_portfolio = task["schema"] == "ati-prepared-shared-account.v1";
    let framed = frame(&task)?;
    let order = if is_portfolio { portfolio::source_order(&task)? } else { historical::source_order(Cursor::new(&framed))? };
    validate_sources(&task, &sources, &order)?;
    replay(output, framed, task, sources, Redis::connect(socket)?, ttl_seconds, trace_limit)
}

pub(crate) fn run_arrow(output: &Path, mut input: impl Read) -> Result<()> {
    let (task, _) = historical::read_plan::<Value>(&mut input)?;
    let framed = frame(&task)?;
    let order = historical::source_order(Cursor::new(&framed))?;
    historical::ready(format!("ARROW SOURCES {}\n", serde_json::to_string(&order)?).as_bytes())?;
    let (read, _) = historical::read_plan::<Option<ArrowRead>>(&mut input)?;
    let Some(ArrowRead { sources, redis_socket, ttl_seconds }) = read else {
        return historical::run(output, Cursor::new(framed).chain(input));
    };
    validate_sources(&task, &sources, &order)?;
    match (redis_socket, ttl_seconds) {
        (Some(socket), Some(ttl)) if socket.is_absolute() && (86_400..=31_536_000).contains(&ttl) => {
            replay(output, framed, task, sources, Redis::connect(&socket)?, ttl, super::studio::trace::DEFAULT_LIMIT)
        }
        (None, None) => replay(output, framed, task, sources, ArrowStream(input), 0, super::studio::trace::DEFAULT_LIMIT),
        _ => Err(invalid("invalid Studio Arrow Redis connection")),
    }
}

fn frame(task: &Value) -> Result<Vec<u8>> {
    let packet = serde_json::to_vec(task)?;
    let size = u32::try_from(packet.len())?;
    Ok(size.to_le_bytes().into_iter().chain(packet).collect())
}

fn validate_sources(task: &Value, sources: &[Source], order: &[(String, String)]) -> Result<()> {
    if !order.iter().map(|(symbol, timeframe)| (symbol.as_str(), timeframe.as_str()))
        .eq(sources.iter().map(|source| (source.symbol.as_str(), source.timeframe.as_str()))) {
        return Err(invalid("frozen Redis source order does not match the historical plan"));
    }
    for source in sources { source.validate()?; }
    if let Some((start, end)) = historical::research_window(&task["request"])? {
        let authorized = |clock| chrono::DateTime::from_timestamp(clock, 0)
            .is_some_and(|time| start <= time && time <= end);
        if sources.iter().any(|source| !authorized(source.start) || !authorized(source.end)
            || source.chunks.iter().any(|chunk| !authorized(chunk.first) || !authorized(chunk.last))) {
            return Err(invalid("research_data_window_violation"));
        }
    }
    Ok(())
}

fn replay(output: &Path, framed: Vec<u8>, task: Value, sources: Vec<Source>,
          input: impl PayloadInput, ttl_seconds: u64, trace_limit: usize) -> Result<()> {
    let is_portfolio = task["schema"] == "ati-prepared-shared-account.v1";
    let chart_source_count = if is_portfolio && task["studioBacktest"].is_object() {
        task["sources"].as_array().expect("validated portfolio sources").len()
    } else { 0 };
    let protection_volume = (!is_portfolio
        && task["workflow"]["runtimeSpecs"]["eeSpec"]["rules"].as_array().into_iter().flatten().any(|rule| {
            rule["enabled"] != false && rule["semantic"] == "protection.staged"
        })).then(|| (task["request"]["symbols"][0].as_str().unwrap_or_default().to_owned(),
                     task["request"]["timeframe"].as_str().unwrap_or_default().to_owned()));
    let transport = RedisBars::new(input, sources, ttl_seconds, is_portfolio, chart_source_count, protection_volume);
    let source = Cursor::new(framed).chain(transport);
    if is_portfolio { portfolio::run_studio_stream(output, source) }
    else { historical::run_with_trace_limit(output, source, trace_limit) }
}

impl Source {
    fn validate(&self) -> Result<()> {
        let width = timeframe_width(&self.timeframe).ok_or_else(|| invalid("invalid frozen Redis timeframe"))?;
        if self.start > self.end || self.chunks.is_empty()
            || self.new_york_offsets.first().is_none_or(|(at, _)| *at > self.start)
            || self.new_york_offsets.iter().any(|(at, offset)| at.rem_euclid(3600) != 0 || !matches!(offset, -18_000 | -14_400))
            || self.new_york_offsets.windows(2).any(|pair| pair[0].0 >= pair[1].0)
            || self.chunks.windows(2).any(|pair| pair[0].last >= pair[1].first)
        {
            return Err(invalid("invalid frozen Redis source coverage"));
        }
        for chunk in &self.chunks {
            if chunk.key.strip_prefix(KEY_PREFIX) != Some(&chunk.checksum) || chunk.checksum.len() != 64
                || !chunk.checksum.bytes().all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
                || !(1..=MAX_ROWS).contains(&chunk.rows) || chunk.first > chunk.last
                || chunk.first.rem_euclid(width) != 0 || chunk.last.rem_euclid(width) != 0
                || chunk.last < self.start || chunk.first > self.end
            {
                return Err(invalid("invalid frozen Redis bar chunk"));
            }
        }
        Ok(())
    }

    fn decode(&self, chunk: &Chunk, payload: Vec<u8>, portfolio: bool, chart: bool,
              protection_volume: bool) -> Result<Vec<u8>> {
        if format!("{:x}", Sha256::digest(&payload)) != chunk.checksum {
            return Err(invalid("prepared Redis bar payload checksum mismatch"));
        }
        let mut reader = StreamReader::try_new(Cursor::new(payload), None)?;
        let schema = reader.schema();
        let metadata = schema.metadata();
        if metadata.get("ati.read_semantics").map(String::as_str) != Some(READ_SEMANTICS)
            || schema.fields().iter().any(|field| {
                !["timestamp", "open", "high", "low", "close", "volume", "revisionAvailableAt", "revision_available_at"]
                    .contains(&field.name().as_str()) && !CLOCK_FIELDS.contains(&field.name().as_str())
                    && field.name() != TRADE_BARS_FIELD
                    && !(protection_volume && field.name() == "averageVolume")
            })
            || schema.fields().iter().map(|field| field.name()).collect::<std::collections::BTreeSet<_>>().len() != schema.fields().len()
        {
            return Err(invalid("invalid native Redis bar schema"));
        }
        let projected: Vec<String> = serde_json::from_str(metadata.get("ati.requested_fields")
            .ok_or_else(|| invalid("missing Redis bar projection evidence"))?)?;
        if CLOCK_FIELDS.iter().any(|field| !projected.iter().any(|name| name == field)) {
            return Err(invalid("incomplete Redis bar-clock projection evidence"));
        }
        if schema.fields().iter().any(|field| field.name() == TRADE_BARS_FIELD)
            && !projected.iter().any(|name| name == TRADE_BARS_FIELD) {
            return Err(invalid("invalid Databento trade-bar projection evidence"));
        }
        let columnar = if portfolio && schema.fields().len() == 6 { COLUMNAR_SOURCE } else { 0 };
        let width = timeframe_width(&self.timeframe).expect("validated frozen source");
        let mut output = Vec::with_capacity(chunk.rows.min(MAX_BATCH) * BAR_BYTES + 4);
        let mut count = 0;
        let mut previous = None;
        for batch in &mut reader {
            let batch = batch?;
            count += batch.num_rows();
            if count > chunk.rows { return Err(invalid("Redis bar payload row count mismatch")); }
            let columns = Series::new(&batch)?;
            let extra_fields = if chart || protection_volume { batch.schema_ref().fields().iter().zip(batch.columns())
                .filter(|(field, _)| chart && !OHLCV_FIELDS.contains(&field.name().as_str())
                    || protection_volume && field.name() == "averageVolume")
                .collect::<Vec<_>>() } else { Vec::new() };
            for start in (0..batch.num_rows()).step_by(MAX_BATCH) {
                let offset = output.len();
                output.extend_from_slice(&0_u32.to_le_bytes());
                let mut emitted = 0_u32;
                let mut chart_bytes = Vec::new();
                for index in start..(start + MAX_BATCH).min(batch.num_rows()) {
                    let label = timestamp_at(columns.times, index)?;
                    if previous.map_or(label != chunk.first, |prior| label <= prior) || label.rem_euclid(width) != 0 {
                        return Err(invalid("Redis bar payload is not on its frozen clock"));
                    }
                    previous = Some(label);
                    if !(self.start..=self.end).contains(&label) { continue; }
                    let close = label.checked_add(width).ok_or_else(|| invalid("invalid Redis bar interval"))?;
                    let offset_slot = self.new_york_offsets.partition_point(|&(at, _)| at <= close) - 1;
                    let clock = (close + i64::from(self.new_york_offsets[offset_slot].1)).rem_euclid(86_400) as i32;
                    output.extend_from_slice(&label.to_le_bytes());
                    output.extend_from_slice(&clock.to_le_bytes());
                    for price in columns.prices { output.extend_from_slice(&price.value(index).to_le_bytes()); }
                    output.extend_from_slice(&columns.volume(index).to_le_bytes());
                    let mut flags = columns.flags(index, close)? | columnar;
                    if flags & DATABENTO_TRADE_BARS != 0 && !matches!(width, 60 | 300) {
                        return Err(invalid("invalid Databento trade-bar interval"));
                    }
                    if !extra_fields.is_empty() {
                        let fields = extra_fields.iter().map(|(field, column)| {
                            Ok((field.name().clone(), chart_value(column.as_ref(), index)?))
                        }).collect::<Result<serde_json::Map<_, _>>>()?;
                        let encoded = serde_json::to_vec(&fields)?;
                        if encoded.len() > MAX_CHART_FIELDS_BYTES {
                            return Err(invalid("RUST_STUDIO_CHART_FIELDS_TOO_LARGE"));
                        }
                        chart_bytes.extend_from_slice(&(encoded.len() as u32).to_le_bytes());
                        chart_bytes.extend_from_slice(&encoded);
                        flags |= CHART_FIELDS;
                    }
                    output.push(flags as u8);
                    emitted += 1;
                }
                if emitted == 0 { output.truncate(offset); }
                else {
                    output[offset..offset + 4].copy_from_slice(&emitted.to_le_bytes());
                    output.append(&mut chart_bytes);
                }
            }
        }
        if count != chunk.rows || previous != Some(chunk.last) {
            return Err(invalid("Redis bar payload does not match frozen row count or end"));
        }
        Ok(output)
    }
}

fn chart_value(column: &dyn Array, index: usize) -> Result<Value> {
    if column.is_null(index) { return Ok(Value::Null); }
    let value = match column.data_type() {
        DataType::Timestamp(_, _) => {
            let clock = chrono::DateTime::from_timestamp(timestamp_at(column, index)?, 0)
                .ok_or_else(|| invalid("invalid prepared chart timestamp"))?;
            Value::String(clock.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
        }
        DataType::Boolean => Value::Bool(column.as_any().downcast_ref::<BooleanArray>().expect("typed closure").value(index)),
        DataType::Float32 => Value::from(f64::from(column.as_primitive::<Float32Type>().value(index))),
        DataType::Float64 => Value::from(column.as_primitive::<Float64Type>().value(index)),
        DataType::Int8 => Value::from(column.as_primitive::<Int8Type>().value(index)),
        DataType::Int16 => Value::from(column.as_primitive::<Int16Type>().value(index)),
        DataType::Int32 => Value::from(column.as_primitive::<Int32Type>().value(index)),
        DataType::Int64 => Value::from(column.as_primitive::<Int64Type>().value(index)),
        DataType::UInt8 => Value::from(column.as_primitive::<UInt8Type>().value(index)),
        DataType::UInt16 => Value::from(column.as_primitive::<UInt16Type>().value(index)),
        DataType::UInt32 => Value::from(column.as_primitive::<UInt32Type>().value(index)),
        DataType::UInt64 => Value::from(column.as_primitive::<UInt64Type>().value(index)),
        DataType::Utf8 => Value::String(column.as_any().downcast_ref::<StringArray>().expect("typed metadata").value(index).to_owned()),
        DataType::LargeUtf8 => Value::String(column.as_any().downcast_ref::<LargeStringArray>().expect("typed metadata").value(index).to_owned()),
        _ => return Err(invalid("unsupported frozen Redis chart metadata type")),
    };
    Ok(value)
}

struct Series<'a> {
    times: &'a dyn Array,
    prices: [&'a Float64Array; 4],
    volumes: &'a dyn Array,
    clock_columns: [Option<&'a dyn Array>; 5],
    closed: [Option<&'a BooleanArray>; 3],
    trade_bars: Option<&'a dyn Array>,
}

impl<'a> Series<'a> {
    fn new(batch: &'a RecordBatch) -> Result<Self> {
        let get = |field| batch.column_by_name(field).map(|column| column.as_ref())
            .filter(|column| column.null_count() == 0).ok_or_else(|| invalid("missing or null native Redis bar column"));
        let times = get("timestamp")?;
        if !matches!(times.data_type(), DataType::Timestamp(_, Some(zone)) if zone.as_ref() == "UTC") {
            return Err(invalid("native Redis bars require typed UTC timestamps"));
        }
        let [open, high, low, close] = ["open", "high", "low", "close"];
        let price = |field| get(field)?.as_any().downcast_ref::<Float64Array>()
            .ok_or_else(|| invalid("native Redis price must be a Float64 column"));
        let volumes = get("volume")?;
        if !matches!(volumes.data_type(), DataType::Float64 | DataType::Int8 | DataType::Int16 | DataType::Int32
            | DataType::Int64 | DataType::UInt8 | DataType::UInt16 | DataType::UInt32 | DataType::UInt64)
        {
            return Err(invalid("unsupported native Redis volume column"));
        }
        let optional = |field| batch.column_by_name(field).map(|column| column.as_ref());
        let clock_columns = ["end", "availableAt", "available_at", "revisionAvailableAt", "revision_available_at"].map(optional);
        if clock_columns.iter().flatten().any(|column| {
            column.data_type() != &DataType::Null
                && !matches!(column.data_type(), DataType::Timestamp(_, Some(zone)) if zone.as_ref() == "UTC")
        }) {
            return Err(invalid("native Redis bar clock column must be a typed UTC timestamp"));
        }
        let mut closed = [None; 3];
        for (slot, name) in closed.iter_mut().zip(["isClosed", "is_closed", "closed"]) {
            if let Some(column) = optional(name) && column.data_type() != &DataType::Null {
                *slot = Some(column.as_any().downcast_ref::<BooleanArray>()
                    .ok_or_else(|| invalid("native Redis closure evidence must be boolean"))?);
            }
        }
        let trade_bars = optional(TRADE_BARS_FIELD).filter(|column| column.data_type() != &DataType::Null);
        if trade_bars.is_some_and(|column| !matches!(column.data_type(), DataType::Utf8 | DataType::LargeUtf8)) {
            return Err(invalid("Databento trade-bar evidence must be a string"));
        }
        Ok(Self { times, prices: [price(open)?, price(high)?, price(low)?, price(close)?],
            volumes, clock_columns, closed, trade_bars })
    }

    fn flags(&self, index: usize, close: i64) -> Result<u16> {
        let mut flags = 0;
        for (field, column) in self.clock_columns.iter().enumerate() {
            if let Some(column) = column.filter(|column| !column.is_null(index)) {
                if timestamp_at(column, index)? != close {
                    return Err(invalid("native Redis bar clock differs from the fixed interval"));
                }
                if field == 0 { flags |= EXPLICIT_END; }
            }
        }
        for (column, flag) in self.closed.into_iter().zip([CLOSED, CLOSED_SNAKE_CASE, CLOSED_PLAIN]) {
            if let Some(column) = column.filter(|column| !column.is_null(index)) {
                if !column.value(index) { return Err(invalid("native Redis payload contains an open bar")); }
                flags |= flag;
            }
        }
        if let Some(column) = self.trade_bars.filter(|column| !column.is_null(index)) {
            let value = chart_value(column, index)?;
            if value.as_str() != Some(TRADE_BARS_VERSION) {
                return Err(invalid("unknown Databento trade-bar evidence"));
            }
            flags |= DATABENTO_TRADE_BARS;
        }
        Ok(flags)
    }

    fn volume(&self, index: usize) -> f64 {
        match self.volumes.data_type() {
            DataType::Int8 => f64::from(self.volumes.as_primitive::<Int8Type>().value(index)),
            DataType::Int16 => f64::from(self.volumes.as_primitive::<Int16Type>().value(index)),
            DataType::Int32 => f64::from(self.volumes.as_primitive::<Int32Type>().value(index)),
            DataType::Int64 => self.volumes.as_primitive::<Int64Type>().value(index) as f64,
            DataType::UInt8 => f64::from(self.volumes.as_primitive::<UInt8Type>().value(index)),
            DataType::UInt16 => f64::from(self.volumes.as_primitive::<UInt16Type>().value(index)),
            DataType::UInt32 => f64::from(self.volumes.as_primitive::<UInt32Type>().value(index)),
            DataType::UInt64 => self.volumes.as_primitive::<UInt64Type>().value(index) as f64,
            _ => self.volumes.as_any().downcast_ref::<Float64Array>().expect("validated Redis volume").value(index),
        }
    }
}

fn timestamp_at(column: &dyn Array, index: usize) -> Result<i64> {
    let (value, scale) = match column.data_type() {
        DataType::Timestamp(TimeUnit::Second, _) => (column.as_primitive::<TimestampSecondType>().value(index), 1),
        DataType::Timestamp(TimeUnit::Millisecond, _) => (column.as_primitive::<TimestampMillisecondType>().value(index), 1_000),
        DataType::Timestamp(TimeUnit::Microsecond, _) => (column.as_primitive::<TimestampMicrosecondType>().value(index), 1_000_000),
        DataType::Timestamp(TimeUnit::Nanosecond, _) => (column.as_primitive::<TimestampNanosecondType>().value(index), 1_000_000_000),
        _ => return Err(invalid("invalid native Redis timestamp column")),
    };
    if value % scale != 0 { return Err(invalid("native Redis bars require whole-second labels")); }
    Ok(value / scale)
}

struct Redis(BufReader<UnixStream>);

trait PayloadInput {
    fn get(&mut self, chunks: &[Chunk]) -> Result<VecDeque<Vec<u8>>>;
    fn renew(&mut self, _chunks: &[Chunk], _ttl: &str) -> Result<()> { Ok(()) }
    fn finish(&mut self) -> Result<()> { Ok(()) }
}

struct ArrowStream<R>(R);

impl<R: Read> PayloadInput for ArrowStream<R> {
    fn get(&mut self, chunks: &[Chunk]) -> Result<VecDeque<Vec<u8>>> {
        let mut payloads = VecDeque::with_capacity(chunks.len());
        for _ in chunks {
            let mut size = [0; 4];
            self.0.read_exact(&mut size)?;
            let size = u32::from_le_bytes(size) as usize;
            if !(1..=MAX_PAYLOAD).contains(&size) {
                return Err(invalid("invalid prepared Arrow payload length"));
            }
            let mut payload = vec![0; size];
            self.0.read_exact(&mut payload)?;
            payloads.push_back(payload);
        }
        Ok(payloads)
    }

    fn finish(&mut self) -> Result<()> {
        if self.0.read(&mut [0])? == 0 { Ok(()) } else { Err(invalid("RUST_STUDIO_TRAILING_INPUT")) }
    }
}

impl Redis {
    fn connect(socket: &Path) -> Result<Self> {
        let stream = UnixStream::connect(socket)?;
        let timeout = Some(Duration::from_secs(15));
        stream.set_read_timeout(timeout)?;
        stream.set_write_timeout(timeout)?;
        Ok(Self(BufReader::new(stream)))
    }

    fn command<'a>(out: &mut Vec<u8>, arguments: impl ExactSizeIterator<Item = &'a str>) -> Result<()> {
        write!(out, "*{}\r\n", arguments.len())?;
        for argument in arguments {
            write!(out, "${}\r\n{argument}\r\n", argument.len())?;
        }
        Ok(())
    }

    fn line(&mut self) -> Result<Vec<u8>> {
        let mut line = Vec::with_capacity(32);
        (&mut self.0).take(128).read_until(b'\n', &mut line)?;
        if !line.ends_with(b"\r\n") {
            return Err(invalid("invalid Redis prepared payload response"));
        }
        line.truncate(line.len() - 2);
        Ok(line)
    }
}

impl PayloadInput for Redis {
    fn get(&mut self, refs: &[Chunk]) -> Result<VecDeque<Vec<u8>>> {
        let mut command = Vec::new();
        let mut args: Vec<_> = refs.iter().map(|item| item.key.as_str()).collect();
        args.insert(0, "MGET");
        Self::command(&mut command, args.into_iter())?;
        self.0.get_mut().write_all(&command)?;
        if self.line()? != format!("*{}", refs.len()).as_bytes() {
            return Err(invalid("incomplete Redis bar payload response"));
        }
        let mut output = VecDeque::with_capacity(refs.len());
        for _ in refs {
            let line = self.line()?;
            if line == b"$-1" { return Err(invalid("prepared Redis bar payload expired")); }
            let size = line.strip_prefix(b"$").and_then(|size| std::str::from_utf8(size).ok())
                .and_then(|size| size.parse::<usize>().ok()).filter(|size| (1..=MAX_PAYLOAD).contains(size))
                .ok_or_else(|| invalid("invalid Redis bar payload length"))?;
            let mut payload = vec![0; size];
            self.0.read_exact(&mut payload)?;
            let mut end = [0; 2];
            self.0.read_exact(&mut end)?;
            if end != *b"\r\n" { return Err(invalid("unterminated Redis bar payload")); }
            output.push_back(payload);
        }
        Ok(output)
    }

    fn renew(&mut self, refs: &[Chunk], ttl: &str) -> Result<()> {
        let mut command = Vec::new();
        for item in refs {
            Self::command(&mut command, ["EXPIRE", &item.key, ttl].into_iter())?;
        }
        self.0.get_mut().write_all(&command)?;
        for _ in refs {
            if !matches!(self.line()?.as_slice(), b":0" | b":1") {
                return Err(invalid("failed to renew the existing prepared Redis bar payload"));
            }
        }
        Ok(())
    }
}

struct RedisBars<P> {
    client: P,
    sources: VecDeque<Source>,
    ttl: String,
    cursor: usize,
    group_start: usize,
    blobs: VecDeque<Vec<u8>>,
    wire: Cursor<Vec<u8>>,
    portfolio: bool,
    chart_source_count: usize,
    protection_volume: Option<(String, String)>,
}

impl<P: PayloadInput> RedisBars<P> {
    fn new(client: P, sources: Vec<Source>, ttl: u64, portfolio: bool, chart_source_count: usize,
           protection_volume: Option<(String, String)>) -> Self {
        Self { client, sources: sources.into(), ttl: ttl.to_string(), cursor: 0,
            group_start: 0, blobs: VecDeque::new(), wire: Cursor::new(Vec::new()), portfolio, chart_source_count,
            protection_volume }
    }

    fn next_bytes(&mut self) -> Result<Option<Vec<u8>>> {
        while let Some(source) = self.sources.front() {
            if self.cursor == source.chunks.len() {
                self.sources.pop_front();
                self.chart_source_count = self.chart_source_count.saturating_sub(1);
                self.cursor = 0;
                return Ok(Some(0_u32.to_le_bytes().to_vec()));
            }
            if self.blobs.is_empty() {
                self.group_start = self.cursor;
                let until = (self.cursor + MGET_BATCH).min(source.chunks.len());
                self.blobs = self.client.get(&source.chunks[self.cursor..until])?;
            }
            let payload = self.blobs.pop_front().expect("complete Redis MGET group");
            let protection_volume = self.protection_volume.as_ref().is_some_and(|(symbol, timeframe)| {
                source.symbol == *symbol && source.timeframe == *timeframe
            });
            let bytes = source.decode(&source.chunks[self.cursor], payload, self.portfolio,
                                      self.chart_source_count > 0, protection_volume)?;
            self.cursor += 1;
            if self.blobs.is_empty() {
                self.client.renew(&source.chunks[self.group_start..self.cursor], &self.ttl)?;
            }
            if !bytes.is_empty() { return Ok(Some(bytes)); }
        }
        self.client.finish()?;
        Ok(None)
    }
}

impl<P: PayloadInput> Read for RedisBars<P> {
    fn read(&mut self, destination: &mut [u8]) -> io::Result<usize> {
        if destination.is_empty() { return Ok(0); }
        let count = self.wire.read(destination)?;
        if count > 0 { return Ok(count); }
        let Some(bytes) = self.next_bytes().map_err(|error| io::Error::other(error.to_string()))? else {
            return Ok(0);
        };
        self.wire = Cursor::new(bytes);
        self.wire.read(destination)
    }
}
