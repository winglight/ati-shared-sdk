use std::{
    collections::BTreeMap,
    fs::File,
    io::{BufRead, BufReader, BufWriter, Write},
    path::Path,
};

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{ReportInput, SYMBOL, Sources, Trade, utc_clock};
use crate::{Result, invalid, json_line};

pub(in crate::recorded) const DEFAULT_LIMIT: usize = 5000;

pub(in crate::recorded) fn computation() -> Value {
    json!({"basis":"ACTUAL_KERNEL_AND_FORMULA_EVALUATOR_INPUT_ROWS","numericOperations":"NOT_COUNTED","invocations":{},"inputRows":{}})
}

pub(super) fn build(
    input: &ReportInput,
    economics: &Path,
    sources: &Sources,
    trades: &[Trade<'_>],
    output: &Path,
    report_only: bool,
) -> Result<Value> {
    let mut event_file = if report_only {
        None
    } else {
        Some(BufWriter::new(File::create_new(
            output.join("events.jsonl"),
        )?))
    };
    let mut signal_file = if report_only {
        None
    } else {
        Some(BufWriter::new(File::create_new(
            output.join("signals.jsonl"),
        )?))
    };
    let fills: BTreeMap<_, _> = trades
        .iter()
        .map(|trade| (trade.fill.time, trade))
        .collect();
    let limit = input.spec.trace_limit;
    let mut retained = Vec::with_capacity(limit);
    let mut digest = Sha256::new();
    let mut counts = BTreeMap::<_, usize>::new();
    let mut filled_days = BTreeMap::<String, usize>::new();
    let (mut observed, mut sequence) = (0, 0);
    let mut active: Option<&Trade> = None;
    let mut signal_epoch = None;
    let mut evidence = BufReader::new(File::open(economics)?);
    let mut line = Vec::new();
    loop {
        line.clear();
        if evidence.read_until(b'\n', &mut line)? == 0 {
            break;
        }
        if line.starts_with(b"[\"BAR\",") && report_only {
            observed += 1;
            continue;
        }
        let row: Vec<Value> = serde_json::from_slice(&line)?;
        let kind = row[0]
            .as_str()
            .ok_or_else(|| invalid("invalid Studio trace kind"))?;
        let time = row[1]
            .as_i64()
            .ok_or_else(|| invalid("invalid Studio trace timestamp"))?;
        let at = utc_clock(time);
        if kind == "BAR" {
            observed += 1;
            let mut held = row[4].clone();
            if let Some(lot) = held.as_array_mut() {
                lot[3] = json!(utc_clock(
                    lot[3]
                        .as_i64()
                        .ok_or_else(|| invalid("invalid marked lot clock"))?
                ));
            }
            if let Some(stream) = &mut event_file {
                json_line(
                    stream,
                    json!({"kind":"BAR","state":[at,row[2],row[3],held,row[5],filled_days]}),
                )?;
            }
            continue;
        }
        if kind == "FILL" {
            active = fills.get(&time).copied();
            if !report_only {
                *filled_days.entry(at[..10].to_owned()).or_default() += 1;
            }
        } else if kind == "SIGNAL" {
            signal_epoch = Some(time);
        }
        let key;
        let mut facts;
        match kind {
            "SIGNAL" | "OPPORTUNITY" | "RISK" | "ORDER" => {
                let source_at =
                    signal_epoch.ok_or_else(|| invalid("missing trace source clock"))?;
                let source = sources
                    .get(&(source_at, 0))
                    .ok_or_else(|| invalid("unbound trace source"))?;
                key = &source.key;
                facts = match kind {
                    "SIGNAL" => {
                        if let Some(stream) = &mut signal_file {
                            json_line(stream, &source.signal)?;
                        }
                        json!({"barIndex":source.index,"action":row[2],"symbol":SYMBOL})
                    }
                    "OPPORTUNITY" => {
                        json!({"positionOpen":row[2],"pendingEntry":row[3],"pendingExit":row[4],"accountAllowed":row[5]})
                    }
                    "RISK" => json!({"allowed":row[2]}),
                    _ => json!({"orderId":source.order_id,"state":row[2],"quantity":1.0}),
                };
            }
            "FILL" | "ORDER_TERMINAL" | "EE_DECISION" | "EE" | "EXIT" => {
                let lot = active.ok_or_else(|| invalid("unbound lot in native trace"))?;
                key = &lot.source.key;
                facts = match kind {
                    "FILL" => {
                        json!({"orderId":lot.source.order_id,"quantity":1.0,"price":lot.fill.price})
                    }
                    "ORDER_TERMINAL" => {
                        json!({"orderId":lot.source.order_id,"lifecycleState":row[2],"appliedEntry":row[3],"reason":"entry_price_touched"})
                    }
                    "EE_DECISION" => json!({"action":row[2],"ruleId":null}),
                    _ => {
                        if lot.exit.time != time {
                            return Err(invalid("trace settlement clock mismatch"));
                        }
                        active = None;
                        json!({"orderId":lot.source.order_id,"tradeId":lot.row["tradeId"],"ruleId":lot.row["eeRuleId"],
                            "reason":lot.exit.reason,"quantity":1.0,"price":lot.exit.price,"grossPnl":lot.exit.gross,
                            "commission":lot.exit.fee,"netPnl":lot.exit.net})
                    }
                };
            }
            _ => return Err(invalid(format!("unsupported native trace event {kind}"))),
        }
        if let Some(stream) = &mut event_file {
            json_line(
                stream,
                json!({"kind":kind,"timestamp":at,"sourceKey":key,"facts":facts}),
            )?;
        }
        let event_time = if matches!(kind, "SIGNAL" | "OPPORTUNITY" | "RISK" | "ORDER") {
            facts["sourceTimestamp"] = json!(at);
            utc_clock(signal_epoch.expect("bound source") + input.spec.primary_bar_seconds)
        } else {
            at
        };
        sequence += 1;
        let event = json!({"sequence":sequence,"kind":kind,"runId":input.spec.run_id,"eventTime":event_time,"sourceSignalKey":key,"facts":facts});
        digest.update(event.to_string());
        digest.update(b"\n");
        *counts.entry(kind.to_owned()).or_default() += 1;
        if retained.len() < limit {
            retained.push(event);
        }
    }
    if observed != input.facts.execution.bars || active.is_some() {
        return Err(invalid("incomplete native Studio trace"));
    }
    if let Some(mut stream) = event_file {
        stream.flush()?;
    }
    if let Some(mut stream) = signal_file {
        stream.flush()?;
    }
    Ok(
        json!({"schemaVersion":"native-execution-trace.v1","runId":input.spec.run_id,"coverage":"ACTUAL_SHARED_KERNEL_OBSERVATIONS",
        "observedBars":observed,"sourceWindowCompleteness":"OWNED_BY_HISTORICAL_DATA_ADMISSION","finalChunkObserved":true,
        "eventCount":sequence,"counts":counts,"computationMetrics":computation(),"eventStreamHash":format!("{:x}",digest.finalize()),
        "limit":limit,"truncated":sequence>limit,"events":retained}),
    )
}
