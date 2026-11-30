//! Project the canonical ledger into the legacy model report's settlement schema.

use std::collections::BTreeMap;

use chrono::{SecondsFormat, Utc};
use serde_json::{Value, json};

use crate::{Result, invalid};

use super::{ReportInput, Trade, metrics::round, take_fields, utc_clock};
use super::super::ml_projection::hash;

pub(super) fn render(input: &ReportInput, trades: &[Trade<'_>], orders: &Value) -> Result<Vec<Value>> {
    let orders = orders["events"].as_array().ok_or_else(|| invalid("model order evidence missing"))?;
    let by_source: BTreeMap<_, _> = orders.iter().enumerate()
        .filter_map(|(ordinal, order)| order["sourceSignalKey"].as_str().map(|key| (key, (ordinal, order))))
        .collect();
    if orders.len() != by_source.len() {
        return Err(invalid("model order evidence identity is not unique"));
    }
    let execution = &input.spec.request.as_ref().ok_or_else(|| invalid("model execution request missing"))?["execution"];
    let slippage = &execution["slippageModel"];
    let at_close = execution["fillModel"] == "bar_close";
    trades.iter().enumerate().map(|(ordinal, trade)| {
        let (order_ordinal, source) = by_source.get(trade.source.key.as_str())
            .ok_or_else(|| invalid("settled model fill has no candidate order"))?;
        let fill = trade.fill;
        let exit = trade.exit;
        let entry_time = utc_clock(fill.time);
        let exit_time = utc_clock(exit.time);
        let mut entry_order = if at_close {
            let mut order = take_fields(source, &["status", "orderType", "timeInForce", "assetSimulation",
                "sourceSignalKey", "timestamp", "quantity"]);
            order["source"] = json!("simulation_execution_model");
            order["pricingModel"] = json!("order_pricing_effective_entry");
            order
        } else {
            let mut order = (*source).clone();
            order["historicalEntryOrderId"] = json!(format!("baseline:entry:{order_ordinal}"));
            order
        };
        entry_order["fillPrice"] = json!(fill.price);
        entry_order["rawFillPrice"] = json!(fill.raw_price);
        entry_order["filledEntryQuantity"] = json!(fill.quantity);
        entry_order["historicalExecution"] = json!({"state":"FILLED","quantity":fill.quantity,
            "price":fill.price,"timestamp":entry_time,"rawPrice":fill.raw_price});
        let protected = exit.protection.as_ref();
        let reason = exit.reason.as_str();
        let order_type = if let Some(fill) = protected {
            if fill.reason == "take_profit" {"LMT"} else {"STP"}
        } else {"MARKET"};
        let price_model = if protected.is_some() { "tick_aligned_protective_order" }
            else if fill.time == exit.time {"entry_protection_after_fill"} else {"bar_close_exit_ledger"};
        let exit_limit = protected.filter(|fill| fill.reason == "take_profit").map(|fill| fill.order_price);
        let mut row = take_fields(&trade.row, &["experimentId", "symbol", "side", "quantity", "pointValue",
            "grossPnl", "commission", "entryCommission", "exitCommission", "pnl", "exitReason", "holdingBars",
            "holdingSeconds", "mfePoints", "maePoints"]);
        row["entryTime"] = json!(entry_time);
        row["entryPrice"] = json!(round(fill.price, 8));
        row["exitTime"] = json!(exit_time);
        row["exitPrice"] = json!(round(exit.price, 8));
        let mut identity = take_fields(&row, &["experimentId", "symbol", "side", "entryTime", "entryPrice", "exitTime", "exitPrice"]);
        identity["ordinal"] = json!(ordinal);
        identity["quantity"] = json!(fill.quantity);
        let key = hash(&identity)?;
        row["tradeId"] = json!(format!("trade_{}", &key[..16]));
        row["executionPriceVersion"] = json!("historical-execution-prices.v2");
        row["slippageEvidence"] = json!({"ticks":slippage["ticks"],"tickSize":slippage["tickSize"],
            "rawEntryPrice":fill.raw_price,"entryPrice":fill.price,"rawExitPrice":exit.raw_price,
            "exitPrice":exit.price,"exitLimitPrice":exit_limit});
        if let Some(snapshot) = trade.row.get("exitEngineDecision") {
            let mut decision = snapshot.clone();
            let context = hash(&json!({"runId":input.spec.run_id,"sourceSignalKey":trade.source.key}))?;
            decision["decisionId"] = json!(format!("ee-decision-{}", &key[..12]));
            decision["contextId"] = json!(format!("ee-pos-{}", &context[..12]));
            decision["timestamp"] = json!(Utc::now().to_rfc3339_opts(SecondsFormat::Micros, false));
            row["exitEngineDecision"] = decision;
        }
        row["entryOrder"] = entry_order;
        row["exitOrder"] = json!({"source":"simulation_trade_ledger","orderType":order_type,
            "fillPrice":row["exitPrice"],"pricingModel":price_model,"reason":reason});
        Ok(row)
    }).collect()
}
