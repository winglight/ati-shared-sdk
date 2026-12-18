//! Signal-time exit diagnostics retained by the legacy simulation report.
//! The execution ledger reconciles actual fills separately from this diagnostic path.

use chrono::{SecondsFormat, Utc};

use crate::recorded::ml_projection::hash;

use super::{Bar, ConditionalExit, EntryOrder, ExitDecision, HardStop, Ledger, Lot, ProfitTarget, Result, Side,
    ReverseRule, SourceSignal, invalid, json, quantize, utc_clock, Value};

struct Position {
    lot: Lot,
    high: f64,
    low: f64,
    stop_rule: Option<String>,
}

#[derive(Default)]
pub(in crate::recorded::single_clock) struct ExitPreview {
    position: Option<Position>,
    pub(in crate::recorded::single_clock) events: Vec<Value>,
}

impl ExitPreview {
    pub(in crate::recorded::single_clock) fn observe(
        &mut self, ledger: &Ledger<'_>, bar: Bar, raw_sources: &[Value], symbol: &str, index: usize,
    ) -> Result<()> {
        let sources = raw_sources.iter().map(|signal| Ledger::projected_source(bar, signal.clone(), symbol))
            .collect::<Result<Vec<_>>>()?;
        if let Some(position) = &mut self.position {
            let reason = position.evaluate(ledger, bar, &sources, &mut self.events)?;
            if let Some(reason) = reason {
                self.position = None;
                if reason != "reverse_signal" { return Ok(()); }
            }
        }
        if let Some(position) = &self.position
            && sources.iter().any(|signal| signal.row["targetPositionTransition"] == true
                && signal.row["targetPosition"].as_i64().is_some_and(|target| target as f64 != position.lot.side.direction()))
        {
            self.events.push(json!({"experimentId":"baseline","timestamp":utc_clock(bar.end),"symbol":symbol,
                "side":position.lot.side.position(),"source":"strategy_spec_target_position_adapter",
                "decision":{"action":{"type":"EXIT_POSITION"},"source":{"owner":"StrategySpec","ruleId":"target-position-transition"}}}));
            self.position = None;
        }
        if self.position.is_none() && let Some((signal,side)) = sources.iter().find_map(|signal| signal.entry_side().map(|side|(signal,side))) {
            let price = signal.row["entryPrice"].as_f64().ok_or_else(|| invalid("ml_exit_preview_price_missing"))?;
            let quantity = signal.row["quantity"].as_f64().unwrap_or(1.0);
            let order = EntryOrder {
                source_time:bar.start,source_index:index,source_occurrence:0,source_key:signal.key.clone(),id:String::new(),
                side,symbol:symbol.to_owned(),feedback_reference:None,next_open:None,required_exit:None,
                references:signal.row["referenceLevels"].clone(),effective_stop:None,model_limit_price:None,
                candidate_atr:None,route_owner:None,
                #[cfg(feature = "studio-script")]
                producer_node_id:None,
            };
            let lot = Lot { entry:bar.start,entry_raw:price,entry_price:price,quantity,initial_quantity:quantity,side,
                initial_stop:None,initial_risk:None,initial_atr:ledger.current_atr(),stop:None,target:None,watermark:price,
                trailing_updated_stop:false,opening_range_trail_active:false,protection:None,
                triggered_partials:Default::default(),mae:0.0,mfe:0.0,bars:0,order,index,
                regular_hours:false,model_exit:None };
            let mut position = Position {lot, high:bar.high, low:bar.low, stop_rule:None};
            if position.evaluate(ledger, bar, &sources, &mut self.events)?.is_none() {
                self.position = Some(position);
            }
        }
        Ok(())
    }
}

impl Position {
    fn evaluate(
        &mut self, ledger: &Ledger<'_>, bar: Bar, signals: &[SourceSignal<'_>], events: &mut Vec<Value>,
    ) -> Result<Option<&'static str>> {
        let lot = &mut self.lot;
        let atr = ledger.current_atr();
        let tick = ledger.terms.tick_size;
        let side = lot.side;
        let direction = side.direction();
        lot.bars += 1;
        self.high = self.high.max(bar.high);
        self.low = self.low.min(bar.low);
        lot.watermark = if side == Side::Long { self.high } else { self.low };
        lot.observe_excursion(bar.high);
        lot.observe_excursion(bar.low);
        let raw_stop = ledger.exit.stop.as_ref().and_then(|(_, stop)| {
            let distance = stop.distance(lot.entry_price, atr)?;
            let raw = lot.entry_price - direction * distance;
            lot.initial_risk.get_or_insert(distance);
            Some(raw)
        });
        let hard_stop = raw_stop.map(|stop| quantize(stop, tick, side == Side::Short));
        let previous_protection_stage = lot.protection.as_ref().and_then(|state| state.active);
        let mut explanation = position_facts(lot, bar, self.high, self.low);
        let terminal = ledger.exit.terminal(lot, bar, atr, hard_stop, signals, None, tick);
        let crossed = lot.stop.filter(|stop| (bar.close - stop) * direction <= 0.0);
        let mut chosen_signal = None;
        let mut order_type = None;
        let (action, reason, rule, priority, layer, target) = if let Some(stop) = crossed
            && terminal.as_ref().is_none_or(|decision| decision.priority < 95)
        {
            explanation["stopThresholdPrice"] = json!(stop);
            explanation["breachPoints"] = json!((bar.close-stop).abs());
            explanation["sourceStop"] = json!("currentStopPrice");
            explanation["sourceStopRuleId"] = json!(self.stop_rule);
            ("EXIT_POSITION", "current_stop_crossed", self.stop_rule.as_deref(), 95, "risk", Some(stop))
        } else if let Some(ExitDecision { reason, rule, priority, signal_index, partial, .. }) = terminal {
            if partial.is_some() {
                return Err(invalid("ml_exit_preview_partial_exit_not_covered"));
            }
            let mut target = Some(bar.close);
            let layer = match reason {
                "reverse_signal" => {
                    let signal = &signals[signal_index.expect("reverse signal owner")];
                    let ownership = ledger.exit.reverse_rule.as_ref().expect("compiled reverse rule");
                    reversal_facts(&mut explanation, side, ownership);
                    chosen_signal = Some(&signal.row);
                    "state"
                }
                "trend_invalidation" => {
                    let Some((_, ConditionalExit::TrendInvalidated { trigger, timeframe })) =
                        ledger.exit.exits.iter().find(|(id, _)| id == rule)
                    else { return Err(invalid("ml_exit_preview_trend_invalidation_rule_missing")); };
                    explanation["triggerMode"] = json!(trigger);
                    explanation["monitorTimeframe"] = json!(timeframe);
                    explanation["trendInvalidated"] = json!(true);
                    "state"
                }
                "time_stop_max_holding" => {
                    let (_, conditional) = ledger.exit.exits.iter().find(|(id, _)| id == rule)
                        .ok_or_else(|| invalid("ml_exit_preview_holding_rule_missing"))?;
                    if let ConditionalExit::MaxHolding { bars, seconds } = conditional {
                        holding_limit_facts(&mut explanation, *bars, *seconds);
                    }
                    "risk"
                }
                "atr_hard_stop_crossed" | "hard_stop_crossed" | "percent_hard_stop_crossed" => {
                    target = hard_stop;
                    order_type = ledger.exit.stop_order_type.as_deref();
                    add_stop_facts(&mut explanation, raw_stop, hard_stop, tick);
                    let stop = &ledger.exit.stop.as_ref().expect("compiled hard stop").1;
                    let distance = stop.distance(lot.entry_price, atr);
                    explanation["hardStopPoints"] = json!(distance);
                    explanation["rawHardStopPoints"] = json!(distance);
                    if let HardStop::Atr { multiplier } = stop {
                        explanation["atr"] = json!(atr);
                        explanation["atrMultiple"] = json!(multiplier);
                    }
                    if let HardStop::Percent(percent) = stop { explanation["percent"] = json!(percent); }
                    "risk"
                }
                "take_profit_rr" | "take_profit_fixed_points" | "take_profit_percent" | "take_profit_atr_multiple" => {
                    let (_, profit) = ledger.exit.target.as_ref().expect("terminal profit rule");
                    let distance = profit.distance(lot.entry_price, side, lot.initial_risk, lot.initial_atr)
                        .ok_or_else(|| invalid("ml_exit_preview_profit_target_missing"))?;
                    target = Some(lot.entry_price + direction * distance);
                    order_type = ledger.exit.target_order_type.as_deref();
                    explanation["takeProfitPoints"] = json!(distance);
                    explanation["takeProfitThresholdPrice"] = json!(target);
                    match profit {
                        ProfitTarget::Rr(rr) => explanation["rr"] = json!(rr),
                        ProfitTarget::Percent(percent) => explanation["percent"] = json!(percent),
                        _ => explanation["initialAtr"] = json!(lot.initial_atr),
                    }
                    "profit"
                }
                _ => return Err(invalid(format!("ml_exit_preview_rule_not_covered:{reason}"))),
            };
            ("EXIT_POSITION", reason, Some(rule), priority, layer, target)
        } else if let Some(adjustment) = ledger.exit.protection_adjustment(lot, hard_stop, bar, atr, ledger.average_volume, tick) {
            let super::ProtectionAdjustment::Stop(stop) = adjustment else {
                return Err(invalid("ml_exit_preview_target_update_not_covered"));
            };
            let layer = if stop.priority == 60 {
                add_stop_facts(&mut explanation, raw_stop, Some(stop.price), tick);
                order_type = ledger.exit.stop_order_type.as_deref();
                "risk"
            } else if let Some(plan) = ledger.exit.staged.as_ref().filter(|plan| plan.rule == stop.rule) {
                let state = lot.protection.as_ref().expect("staged adjustment has protection state");
                add_stop_facts(&mut explanation, state.price, Some(stop.price), tick);
                let stage = plan.explanation(state, previous_protection_stage);
                explanation.as_object_mut().expect("position explanation is an object")
                    .extend(stage.as_object().expect("protection explanation is an object").clone());
                "profit"
            } else {
                return Err(invalid("ml_exit_preview_profit_stop_not_covered"));
            };
            let (action, _) = adjustment.apply(lot);
            self.stop_rule = Some(stop.rule.to_owned());
            let reason = if action == "PLACE_STOP" {"initial_stop"} else {"tighten_stop"};
            (action, reason, Some(stop.rule), stop.priority, layer, Some(stop.price))
        } else {
            ("NO_ACTION", "no_rule_triggered", None, 0, "none", None)
        };
        let context_key = hash(&json!({"sourceSignalKey":lot.order.source_key}))?;
        let decision_key = hash(&json!({"context":context_key,"timestamp":bar.end}))?;
        events.push(json!({"experimentId":"baseline","timestamp":utc_clock(bar.end),"symbol":lot.order.symbol,
            "side":side.position(),"source":"evaluate_ee","signal":chosen_signal,
            "decision":{"eeId":ledger.exit.decision_spec_id,"contextId":format!("ee-pos-{}", &context_key[..12]),
                "decisionId":format!("ee-decision-{}", &decision_key[..12]),
                "timestamp":Utc::now().to_rfc3339_opts(SecondsFormat::Micros,false),"action":{"type":action,"reason":reason,"targetPrice":target,
                "orderType":order_type,"quantity":lot.quantity,"closePercent":null},
            "source":{"layer":layer,"ruleId":rule,"priority":priority},"explanation":explanation,
            "safety":{"duplicateAction":false,"monotonicStopValidated":true,"riskLayerOverridden":false}}}));
        Ok((action == "EXIT_POSITION").then_some(reason))
    }
}

fn add_stop_facts(explanation: &mut Value, raw: Option<f64>, stop: Option<f64>, tick: f64) {
    explanation["rawStopThresholdPrice"] = json!(raw);
    explanation["stopThresholdPrice"] = json!(stop);
    explanation["priceIncrement"] = json!(tick);
}

#[derive(Default)]
pub(super) struct AppliedExit {
    bounds: Option<(f64, f64)>,
    pub(super) decision: Option<Value>,
}

impl AppliedExit {
    pub(super) fn observe(&mut self, bar: Bar) {
        self.bounds = Some(self.bounds.map_or((bar.high, bar.low),
            |(high, low)| (high.max(bar.high), low.min(bar.low))));
    }

    pub(super) fn terminal_decision(
        &self, lot: &Lot, bar: Bar, rules: &super::ExitRules, decision: &ExitDecision<'_>,
    ) -> Option<Value> {
        let (high, low) = self.bounds.unwrap_or((bar.high, bar.low));
        let (high, low) = (high.max(lot.entry_price), low.min(lot.entry_price));
        let mut explanation = position_facts(lot, bar, high, low);
        let direction = lot.side.direction();
        let favorable = if lot.side == Side::Long { high } else { low };
        let adverse = if lot.side == Side::Long { low } else { high };
        explanation["mfePoints"] = json!(((favorable-lot.entry_price)*direction).max(0.0));
        explanation["maePoints"] = json!(((adverse-lot.entry_price)*-direction).max(0.0));
        let layer = match decision.reason {
            "reverse_signal" => {
                reversal_facts(&mut explanation, lot.side, rules.reverse_rule.as_ref()?);
                "state"
            }
            "time_stop_max_holding" => {
                let (_, limit) = rules.exits.iter().find(|(id, _)| id == decision.rule)?;
                let ConditionalExit::MaxHolding { bars, seconds } = limit else { return None };
                holding_limit_facts(&mut explanation, *bars, *seconds);
                "risk"
            }
            _ => return None,
        };
        Some(json!({"eeId":rules.decision_spec_id,"action":{"type":"EXIT_POSITION","reason":decision.reason,
            "targetPrice":bar.close,"orderType":null,"quantity":lot.quantity,"closePercent":null},
            "source":{"layer":layer,"ruleId":decision.rule,"priority":decision.priority},"explanation":explanation,
            "safety":{"duplicateAction":false,"monotonicStopValidated":true,"riskLayerOverridden":false}}))
    }

}

fn position_facts(lot: &Lot, bar: Bar, high: f64, low: f64) -> Value {
    let movement = (bar.close - lot.entry_price) * lot.side.direction();
    json!({"currentPrice":bar.close,"entryPrice":lot.entry_price,
        "currentRR":lot.initial_risk.filter(|risk| *risk>0.0).map_or(0.0,|risk|movement/risk),
        "initialRiskPoints":lot.initial_risk,"unrealizedPnLPoints":movement,"holdingBars":lot.bars,
        "holdingSeconds":bar.end-lot.entry,"highWatermark":high,"lowWatermark":low,
        "mfePoints":lot.mfe,"maePoints":lot.mae,"previousStopPrice":lot.stop,"previousTakeProfitPrice":lot.target})
}

fn reversal_facts(explanation: &mut Value, side: Side, rule: &ReverseRule) {
    explanation["positionSide"] = json!(side.position().to_ascii_lowercase());
    explanation["signalSide"] = json!(if side == Side::Long {"short"} else {"long"});
    explanation["signalAction"] = json!(if side == Side::Long {"SELL"} else {"BUY"});
    explanation["signalRouteKey"] = Value::Null;
    explanation["ownerRouteKey"] = Value::Null;
    explanation["ownershipScope"] = json!(if rule.owner_only {"entry_route_only"} else {"any_route"});
    explanation["policy"] = json!(if rule.reduce_only {"reduce_only"} else {"close_only"});
}

fn holding_limit_facts(explanation: &mut Value, bars: u64, seconds: i64) {
    explanation["maxBars"] = json!(if bars == u64::MAX {0} else {bars});
    explanation["maxSeconds"] = json!(if seconds == i64::MAX {0} else {seconds});
}
