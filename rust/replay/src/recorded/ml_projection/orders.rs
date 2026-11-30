//! Candidate order diagnostics for historical model replay. Actual fills are owned by the ledger.

use std::collections::BTreeSet;

use chrono::{SecondsFormat, Utc};
use serde_json::{Value, json};

use crate::{Result, invalid};

use super::hash;
use super::super::studio::{asset_execution::{Calibration, Estimate}, metrics::round};

const CALENDAR_DAYS: f64 = 365.25;
const TRADING_DAYS: f64 = 250.0;

pub(in crate::recorded) fn estimate_orders(
    risk_events: &[Value], request: &Value, run_id: &str, start: i64, end: i64, calibration: Option<&Calibration>,
) -> Result<Value> {
    let execution = &request["execution"];
    let slippage = execution["slippageTicks"].as_array().ok_or_else(|| invalid("ml_order_slippage_scenarios_missing"))?;
    let max_slippage = slippage.iter().filter_map(Value::as_f64).reduce(f64::max).unwrap_or(0.0);
    let mut orders = Vec::new();
    for risk in risk_events {
        if !matches!(risk["side"].as_str(), Some("BUY" | "SELL")) || risk["decision"] != "allow" {
            continue;
        }
        let price = risk["signal"]["price"].as_f64().ok_or_else(|| invalid("ml_order_price_missing"))?;
        let quantity = risk["quantity"].as_f64().ok_or_else(|| invalid("ml_order_quantity_missing"))?;
        let estimate = Estimate::new(quantity, price, price, calibration);
        let signal = execution_signal(risk, request);
        let market = execution["fillModel"] == "next_bar_open";
        let order_type = if market { "MKT" } else { "LMT" };
        let pricing = if market {
            json!({"status":"priced","entryMode":"MARKET","limitFormula":null,"fallback":null,"fallbackApplied":false,
                "limitPrice":null,"effectiveEntryPrice":price,"pricingSource":"historical_signal_price",
                "reason":"No entry pricing policy configured; market order uses historical signal price for asset-level simulation."})
        } else {
            json!({"status":"priced","entryMode":"DIRECT_LIMIT","limitFormula":"last","fallback":"REJECT_IF_NO_PRICE",
                "fallbackApplied":false,"limitPrice":price,"effectiveEntryPrice":price,
                "pricingSource":"historical_last_proxy","reason":"Order pricing resolved."})
        };
        let mut checks = vec![
            check("order_type", "allow", "order type is supported", json!({})),
            check("time_in_force", "allow", "time-in-force is supported", json!({})),
            check("quantity", if quantity > 0.0 {"allow"} else {"reject"},
                if quantity > 0.0 {"quantity is positive"} else {"quantity must be positive"}, json!({"quantity":quantity})),
            check("live_permission", "allow", "live order permission passed", json!({"allowLiveOrders":false,"channel":"paper"})),
        ];
        if !market {
            checks.push(check("limit_price", if price > 0.0 {"allow"} else {"reject"},
                if price > 0.0 {"limit price is available"} else {"limit order requires a positive limit price"}, json!({"limitPrice":price})));
        }
        checks.push(check("quote_freshness", "not_configured", "quote freshness guard is not configured",
            json!({"rejectIfStaleQuoteSeconds":0.0})));
        let fillability = if market {
            json!({"status":"market_order","reason":"market order is treated as immediately executable by the asset execution estimator",
                "observedQuote":{"ask":null,"bid":null}})
        } else {
            json!({"status":"not_evaluated","reason":"limit fillability requires bid/ask quote inputs in replay signal",
                "limitPrice":price,"observedQuote":{"ask":null,"bid":null}})
        };
        let mut order = json!({"sourceSignalKey":risk["sourceSignalKey"],"experimentId":"baseline",
            "timestamp":risk["timestamp"],"symbol":risk["symbol"],"side":risk["side"],
            "quantity":quantity,"orderType":order_type,"timeInForce":"DAY","orderMode":"PAPER_OR_RESEARCH_ONLY",
            "channel":"paper","allowLiveOrders":false,"requiresHumanReview":true,
            "orderGuard":{"maxSlippageTicks":max_slippage,"rejectIfStaleQuoteSeconds":0.0},
            "orderPricing":pricing,"orderRunnerPlan":null,"attachedOrders":[],
            "commissionModel":execution["commissionModel"],"fillModel":execution["fillModel"],
            "slippageTicks":slippage,"entryPrice":price,"orderSpec":{},"signal":signal});
        let errors = checks.iter().filter(|check| check["decision"] == "reject")
            .filter_map(|check| check["reason"].as_str()).collect::<Vec<_>>();
        if errors.is_empty() {
            order["brokerValidation"] = json!({"decision":"allow","reason":"broker simulation validation passed",
                "checks":checks,"routing":{"route":null,"venue":null}});
            order["status"] = json!("simulated");
            let timestamp = risk["timestamp"].as_str().ok_or_else(|| invalid("ml_order_timestamp_missing"))?;
            let key = risk["sourceSignalKey"].as_str().ok_or_else(|| invalid("ml_order_source_identity_missing"))?;
            let side = risk["side"].as_str().ok_or_else(|| invalid("ml_order_side_missing"))?;
            let trace_id = format!("{run_id}:baseline:{timestamp}:{side}:{key}");
            let identity = hash(&json!(trace_id))?;
            let simulation_id = format!("sr_{}", &identity[..12]);
            let plan_id = format!("ep_{}", &identity[12..24]);
            let evaluated_at = Utc::now().to_rfc3339_opts(SecondsFormat::Micros, false);
            let warnings = if calibration.is_none() {
                vec!["calibration profile ignored: insufficient or invalid empirical samples"]
            } else { Vec::new() };
            order["assetSimulation"] = json!({"model":"sim_service.estimate","status":"ok","cacheHit":false,
                "simRunId":simulation_id,"execPlanId":plan_id,
                "summary":estimate.summary(),"recommendations":estimate.recommendations(),
                "diagnostics":{"latency_ms":20,"weights_effective_n":null,"warnings":warnings,"evaluated_at":evaluated_at,
                    "calibrated":calibration.is_some(),"calibrationSampleCount":calibration.map(Calibration::sample_count),
                    "calibrationSource":calibration.map(|_| "orders.order_fills"),
                    "source":"ati_shared_sdk.simulation.service.SimulationService.estimate",
                    "decisionTraceId":trace_id,"signalTimestamp":timestamp}});

            order["orderLifecycle"] = json!({"state":"submitted","terminal":false,"source":"asset_simulation",
                "reason":"submitted to asset-level execution estimator","estimateStatus":"ok","fillability":fillability,
                "simRunId":simulation_id,"execPlanId":plan_id});
        } else {
            let reason = errors.join("; ");
            order["brokerValidation"] = json!({"decision":"reject","reason":reason,"checks":checks,
                "routing":{"route":null,"venue":null}});
            order["status"] = json!("rejected_by_broker_simulation");
            order["rejectionReason"] = json!(reason);
            order["assetSimulation"] = Value::Null;
            order["orderLifecycle"] = json!({"state":"rejected","terminal":true,
                "source":"broker_simulation_validation","reason":reason,"fillability":fillability});
        }
        orders.push(order);
    }
    Ok(order_diagnostics(orders, start, end))
}

pub(in crate::recorded) fn retain_final_orders(
    estimates: &Value, risks: &[Value], start: i64, end: i64,
) -> Result<Value> {
    let blocked: BTreeSet<_> = risks.iter().filter(|event| event["decision"] == "block")
        .filter_map(|event| event["sourceSignalKey"].as_str()).collect();
    let estimates = estimates["events"].as_array().ok_or_else(|| invalid("model order evidence missing"))?;
    let orders = estimates.iter().enumerate().filter_map(|(index, order)| {
        let key = order["sourceSignalKey"].as_str()?;
        if blocked.contains(key) { return None; }
        let mut order = order.clone();
        order["historicalEntryOrderId"] = json!(format!("baseline:entry:{index}"));
        Some(order)
    }).collect();
    Ok(order_diagnostics(orders, start, end))
}

fn order_diagnostics(orders: Vec<Value>, start: i64, end: i64) -> Value {
    let mut totals = [0.0; 3];
    let mut simulated = 0;
    for order in &orders {
        if order["status"] != "simulated" { continue; }
        let summary = &order["assetSimulation"]["summary"];
        for (total, field) in totals.iter_mut().zip(["expected_slippage","fill_prob_30s","p_loss"]) {
            *total += summary[field].as_f64().unwrap_or_default();
        }
        simulated += 1;
    }
    let days = ((end - start) as f64 / 86_400.0).max(1.0 / 86_400.0);
    let annual = orders.len() as f64 / days * CALENDAR_DAYS;
    let [slippage, fill, loss] = totals.map(|amount| round(amount / simulated.max(1) as f64, 4));
    json!({"events":orders,"metrics":{
        "orderEvents":orders.len(),"windowDays":round(days,2),"annualizedOrders":round(annual,4),
        "avgOrdersPerDay":round(annual/TRADING_DAYS,4),"simulatedOrderEvents":simulated,
        "rejectedOrderEvents":orders.len()-simulated,"assetSimulationTimeouts":0,
        "avgExpectedSlippage":slippage,"avgFillProbability":fill,"avgPLoss":loss,
    }})
}

fn check(name: &str, decision: &str, reason: &str, metrics: Value) -> Value {
    json!({"check":name,"decision":decision,"reason":reason,"metrics":metrics})
}

pub(in crate::recorded) fn execution_signal(risk: &Value, request: &Value) -> Value {
    let mut signal = risk["signal"].clone();
    signal["riskDecision"] = risk["decision"].clone();
    signal["riskAdjustments"] = risk["adjustments"].clone();
    runtime_exit_priority(&mut signal, request);
    signal
}

pub(in crate::recorded) fn runtime_exit_priority(signal: &mut Value, request: &Value) {
    if request["exitEngine"]["source"] == "strategy_signal" {
        return;
    }
    if let Some(row) = signal.as_object_mut() {
        row.retain(|key, _| !matches!(key.as_str(),
            "stopLoss" | "stop_loss" | "stopPrice" | "stop_price" | "takeProfits" | "take_profit_targets"
            | "takeProfit" | "take_profit" | "targetPrice" | "target_price" | "atrMultiple" | "atr_multiple"
            | "stopDistancePoints" | "stop_distance_points" | "hardStopPoints" | "initialRiskPoints"));
    }
    signal["exitPrioritySource"] = json!("runtime_ee_spec");
}
