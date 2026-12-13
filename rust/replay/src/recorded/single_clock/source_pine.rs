use chrono::{DateTime, Timelike};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, indicators::Ema, invalid};

use super::{Bar, lifecycle::Ledger, report::{Capture, Plan}, source_score, technical::PineAtr};
use super::super::{ReportInput, Side};

const RSI_LENGTH: usize = 14;
const CONTRACT_VERSION: &str = "pine-ema-reclaim.v1";
const SOURCE_HASH: &str = "ad71408260cc688413b66fc341059ac5b0261d4d05455fddc26dc993c8f55c0f";
const SOURCE_CODE_HASH: &str = "0f4e98c09228ff32e877b12671205d34337108cae71386cb82a2dc7a7fb684d2";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(in crate::recorded) struct HistoryReceipt {
    schema_version: String,
    symbol: String,
    timeframe: String,
}

pub(in crate::recorded) struct Contract {
    pub(super) contract_hash: String,
    pub(super) history_binding_hash: String,
    pub(in crate::recorded) origin: i64,
    pub(super) fee_per_side: f64,
    pub(super) fee_override_hash: Option<String>,
    score: Option<source_score::Plan>,
}

fn digest(value: &Value) -> String {
    format!("{:x}", Sha256::digest(value.to_string()))
}

impl Contract {
    pub(in crate::recorded) fn validate(request: &Value, workflow: &Value, receipt: Option<&HistoryReceipt>,
                                        certified_calendar_hash: Option<&str>, effective_risk: Option<&Value>, admission: bool) -> Result<Self> {
        let terms = &request["execution"];
        let source = &terms["sourceExecutionContract"];
        let symbol = request["symbols"][0].as_str().filter(|symbol| matches!(*symbol, "MNQ" | "NQ"))
            .ok_or_else(|| invalid("source_execution_instrument_mismatch"))?;
        let instrument = format!("future.{symbol}");
        if request["symbols"] != json!([symbol]) || source["instrumentId"] != instrument {
            return Err(invalid("source_execution_instrument_mismatch"));
        }
        let expected = json!({
            "schemaVersion": CONTRACT_VERSION, "sourceHash": SOURCE_HASH, "sourceCodeHash": SOURCE_CODE_HASH,
            "executionMode":"historical_standard_ohlc.v1", "entrySemantics":"pine-ema-reclaim-defaults.v1",
            "evaluationPolicy":"historical_bar_close_no_fill_recalculation.v1", "processOrdersOnClose":true,
            "calcOnEveryTick":true, "calcOnOrderFills":false, "useBarMagnifier":false,
            "emaTrendLength":100,"emaFastLength":21,"rsiLength":14,"rsiLongMin":52,"rsiShortMax":48,
            "atrLength":14,"atrAlgorithm":"pine_rma_tr_true.v1","stopAtrMultiple":1.2,"targetAtrMultiple":1.6,
            "useTrail":false,"useVWAP":false,"useSession":true,"session":"0930-1600","sessionTimezone":"America/Chicago",
            "sessionTimezoneBasis":"instrument_exchange","instrumentId":instrument,"quantity":1,"initialCapital":10000,
            "commissionModel":"cash_per_contract","commissionPerContract":0.5,"longEntryId":"Long","shortEntryId":"Short",
            "longExitId":"L-Exit","shortExitId":"S-Exit","priceBasis":"pre_fill_position_average","bracketUpdate":"replace_both_at_evaluation",
        });
        if *source != expected || workflow["metadata"]["sourceExecutionContract"] != expected {
            return Err(invalid("source_execution_workflow_binding_mismatch"));
        }
        let contract_hash = digest(source);
        if workflow["metadata"]["sourceExecutionContractHash"] != contract_hash {
            return Err(invalid("source_execution_workflow_binding_mismatch"));
        }
        let binding = &terms["sourceExecutionHistoryBinding"];
        let origin = binding["historyOrigin"].as_str().ok_or_else(||invalid("source_execution_history_binding_required"))?;
        let origin = DateTime::parse_from_rfc3339(origin)?.timestamp();
        if binding["schemaVersion"] != "source-execution-history-binding.v1"
            || binding["atrSeedPolicy"] != "full_history_origin.v1" || binding["contractHash"] != contract_hash
        {
            return Err(invalid("source_execution_history_binding_required"));
        }
        if let Some(receipt) = receipt {
            if receipt.schema_version != "source-execution-history-receipt.v1" || receipt.symbol != symbol
                || request["timeframe"] != receipt.timeframe
            {
                return Err(invalid("source_execution_actual_history_receipt_mismatch"));
            }
        } else if !admission {
            return Err(invalid("source_execution_actual_history_receipt_mismatch"));
        }
        let fill_model = terms["fillModel"].as_str().or_else(|| terms["fillModel"]["type"].as_str());
        if terms["initialCash"].as_f64() != Some(10_000.0) || terms["defaultQuantity"].as_f64() != Some(1.0)
            || fill_model != Some("bar_close") || terms["slippageModel"]["ticks"].as_f64() != Some(0.0)
            || !matches!(terms["commissionModel"].as_str(), Some("cash_per_contract" | "per_contract"))
            || !matches!(terms["allowPyramiding"], Value::Null | Value::Bool(false)) || terms["flattenAtEnd"] != false
            || !(terms["maxHoldingBars"].is_null() || terms["maxHoldingBars"].as_u64() == Some(0))
        {
            return Err(invalid("source_execution_cost_quantity_fill_mismatch"));
        }
        if ["costProfileId", "fillProfileId", "executionProfileId", "strategyEntryGeometry",
            "strategyEntryPriceBounds", "strategySessionClose", "strategyEntryCountLimit", "strategySessionEntryLimit",
            "strategyNextOpenSchedule", "dailyExecutionClock", "entryCapacitySpec", "researchObservedBarPolicy",
            "researchSessionWindows", "researchInputSessionContract", "researchDataWindow"]
            .iter().any(|&policy| !terms[policy].is_null()) {
            return Err(invalid("source_execution_conflicting_policy"));
        }
        if terms["hardLimits"].as_object().is_some_and(|limits| !limits.is_empty())
            || !terms["intradayFlatPolicy"].is_null() {
            return Err(invalid("source_execution_conflicting_task_limits"));
        }
        if effective_risk.filter(|spec| spec["enabled"] != false).is_some_and(|spec| {
            spec["rules"].as_object().into_iter().flat_map(|groups| groups.values())
                .flat_map(|group| group.as_array().into_iter().flatten()).any(|rule| rule["enabled"] != false)
        }) {
            return Err(invalid("source_execution_conflicting_risk"));
        }
        let expected_exit = json!({"ruleId":"source-pine-atr-bracket", "layer":"state",
            "semantic":"source_execution.pine_atr_bracket.v1", "enabled":true,
            "triggerParams":{"schemaVersion":CONTRACT_VERSION,"sourceHash":SOURCE_HASH,"sourceCodeHash":SOURCE_CODE_HASH,
                "contractHash":contract_hash,"instrumentId":instrument}});
        let mut exits = workflow["runtimeSpecs"]["eeSpec"]["rules"].as_array().into_iter().flatten()
            .filter(|rule| rule["enabled"] != false);
        if exits.next().is_none_or(|rule| expected_exit.as_object().expect("source rule").iter()
            .any(|(key, value)| rule[key] != *value)) || exits.next().is_some()
        {
            return Err(invalid("source_execution_ee_marker_mismatch"));
        }
        let exit = &request["exitEngine"];
        let compiled = &exit["compiledSpec"];
        if exit["source"] == "strategy_signal" || exit["source"] == "scenario" && compiled.is_null() {
            return Err(invalid("source_execution_compiled_ee_marker_mismatch"));
        }
        if !compiled.is_null() {
            let layers = &compiled["strategyEESpec"]["layers"];
            let expected_rule = json!({"ruleId":expected_exit["ruleId"],"layer":"state","type":"sourceExecution",
                "enabled":true,"params":expected_exit["triggerParams"]});
            let mut active = ["risk","profit","state"].into_iter().flat_map(|layer| layers[layer].as_array().into_iter().flatten())
                .filter(|rule| rule["enabled"] != false);
            if compiled["enabled"] != true || !compiled["legacyAssetEESpec"].is_null()
                || active.next() != Some(&expected_rule) || active.next().is_some() {
                return Err(invalid("source_execution_compiled_ee_marker_mismatch"));
            }
        }
        let fee_override = terms.get("sourceExecutionFeeOverride").filter(|value| !value.is_null());
        let (fee_per_side, fee_override_hash) = if let Some(fee) = fee_override {
            let expected_fee = json!({
                "schemaVersion":"source-execution-fee-override.v1",
                "selectionBasis":"EXPLICIT_RESEARCH_FEE_PROFILE",
                "sourceContractHash":contract_hash,"instrumentId":instrument,
                "feeProfileId":"fee_profile.ibkr_default.v2","feeProfileVersion":"2",
                "feeProfileHash":"sha256:6823eae0b51aa9c0840aa644e1f3ba1f7d0655f69133255229912f9097c3c877",
            });
            if *fee != expected_fee || terms["feeProfileId"] != fee["feeProfileId"]
                || !terms["commissionPerContract"].is_null()
            {
                return Err(invalid("source_fee_override_execution_mismatch"));
            }
            let per_side = if symbol == "MNQ" { 0.61 } else { 0.85 };
            (per_side, Some(digest(fee)))
        } else {
            if !terms["feeProfileId"].is_null() || terms["commissionPerContract"].as_f64() != Some(0.5) {
                return Err(invalid("source_execution_cost_quantity_fill_mismatch"));
            }
            (0.5, None)
        };
        let mut owner = Self { contract_hash, history_binding_hash:digest(binding), origin, fee_per_side, fee_override_hash, score:None };
        owner.score = source_score::Plan::compile(request, &owner, certified_calendar_hash)?;
        Ok(owner)
    }

    pub(super) fn score_bounds(&self) -> Option<(i64, i64, i64)> {
        self.score.as_ref().map(|score| (self.origin, score.start, score.end))
    }

    pub(in crate::recorded) fn check(self, workflow: &Value, start: i64, plan: &Plan) -> Result<()> {
        Ledger::source_owned(workflow, start, plan, &self)?;
        Ok(())
    }

    pub(in crate::recorded) fn replay(mut self, workflow: Value, bars: impl Iterator<Item=Result<Bar>>,
                                    plan: &Plan, mut capture: Capture<'_>, start: i64, digest: String) -> Result<ReportInput> {
        let mut ledger = Ledger::source_owned(&workflow, start, plan, &self)?;
        let mut state = State::new();
        let symbol = plan.request["symbols"][0].as_str().expect("source-owned symbol");
        let fixed_quantity = plan.request["execution"]["researchQuantity"].is_object();
        let mut scoring = self.score.take().map(source_score::Ledger::new);
        let mut last = None;
        let mut scored = 0;
        for (index, row) in bars.enumerate() {
            let bar = row?;
            if index == 0 && bar.start != self.origin {
                return Err(invalid("source_execution_history_origin_missing"));
            }
            if scoring.as_ref().is_some_and(source_score::Ledger::exhausted) {
                continue;
            }
            if let Some(score) = &scoring {
                if score.ended_before(bar.start) { continue; }
            }
            if bar.start < start {
                state.seed(bar)?;
                continue;
            }
            let events = ledger.source_bar(&mut state, &self, symbol, bar, fixed_quantity, scoring.as_mut())?;
            capture.observe(bar, scored, events)?;
            last = Some(bar);
            scored += 1;
        }
        let bar = last.ok_or_else(||invalid("source_execution_report_last_bar_missing"))?;
        capture.source_accounting = Some(ledger.source_accounting(&self, bar));
        capture.source_observations(ledger.finish_source_observations()?);
        capture.open_entries = ledger.open_entries();
        capture.source_scoring = scoring.map(source_score::Ledger::finish).transpose()?;
        let execution = ledger.execution.ok_or_else(||invalid("missing source-owned execution facts"))?;
        capture.finish(execution, workflow, digest)
    }
}

#[derive(Clone, Copy)]
pub(in crate::recorded) struct Position {
    pub(in crate::recorded) entered: i64,
    pub(in crate::recorded) side: Side,
    pub(in crate::recorded) price: f64,
}

#[derive(Clone, Copy)]
struct Bracket {
    owner: Position,
    effective_at: i64,
    stop: f64,
    target: f64,
}

pub(super) struct Fill {
    pub(super) price: f64,
    pub(super) time: i64,
    pub(super) reason: &'static str,
}

#[derive(Default)]
pub(super) struct Decision {
    pub(super) entry: Option<Side>,
    pub(super) exit: Option<Fill>,
    bracket: Option<Bracket>,
}

pub(super) struct State {
    trend: Ema,
    fast: Ema,
    atr: PineAtr,
    gain: f64,
    loss: f64,
    deltas: usize,
    previous: Option<(i64, f64, f64)>,
    bracket: Option<Bracket>,
}

impl State {
    pub(super) fn new() -> Self {
        Self { trend:Ema::new(100), fast:Ema::new(21), atr:PineAtr::new(14), gain:0.0, loss:0.0,
            deltas:0, previous:None, bracket:None }
    }

    pub(super) fn seed(&mut self, bar: Bar) -> Result<()> {
        self.update(bar)?;
        Ok(())
    }

    fn update(&mut self, bar: Bar) -> Result<(Option<Side>, Option<f64>)> {
        if self.previous.is_some_and(|(time, _, _)| time >= bar.start) {
            return Err(invalid("source signal requires positive close and increasing bar times"));
        }
        let trend = self.trend.update(bar.close);
        let fast = self.fast.update(bar.close);
        let atr = self.atr.update(bar);
        let mut entry = None;
        if let Some((_, previous_close, previous_fast)) = self.previous {
            let change = bar.close - previous_close;
            let gain = change.max(0.0);
            let loss = (-change).max(0.0);
            if self.deltas < RSI_LENGTH {
                self.deltas += 1;
                self.gain += gain;
                self.loss += loss;
                if self.deltas == RSI_LENGTH {
                    self.gain /= RSI_LENGTH as f64;
                    self.loss /= RSI_LENGTH as f64;
                }
            } else {
                let alpha = 1.0 / RSI_LENGTH as f64;
                self.gain = alpha * gain + (1.0 - alpha) * self.gain;
                self.loss = alpha * loss + (1.0 - alpha) * self.loss;
            }
            let local = DateTime::from_timestamp(bar.start, 0).expect("validated source bar clock")
                .with_timezone(&chrono_tz::America::Chicago);
            let minute = local.hour() * 60 + local.minute();
            if (570..960).contains(&minute) && self.deltas == RSI_LENGTH && (self.gain != 0.0 || self.loss != 0.0) {
                let rsi = if self.loss == 0.0 { 100.0 } else { 100.0 - 100.0 / (1.0 + self.gain / self.loss) };
                if previous_close < previous_fast && bar.close > fast && bar.close > trend && rsi >= 52.0 {
                    entry = Some(Side::Long);
                } else if previous_close > previous_fast && bar.close < fast && bar.close < trend && rsi <= 48.0 {
                    entry = Some(Side::Short);
                }
            }
        }
        self.previous = Some((bar.start, bar.close, fast));
        Ok((entry, atr))
    }

    pub(super) fn old_protection(&mut self, position: Option<Position>, bar: Bar) -> Result<Option<Fill>> {
        let Some(bracket) = self.bracket else { return Ok(None) };
        if position.is_none_or(|position| position.entered != bracket.owner.entered || position.side != bracket.owner.side) {
            return Err(invalid("source_execution_bracket_position_mismatch"));
        }
        if bracket.effective_at > bar.start {
            return Err(invalid("source_execution_bracket_not_yet_effective"));
        }
        let direction = bracket.owner.side.direction();
        let gap_stop = (bar.open - bracket.stop) * direction <= 0.0;
        let gap_target = (bar.open - bracket.target) * direction >= 0.0;
        let fill = if gap_stop || gap_target {
            Fill {price:bar.open,time:bar.start,reason:if gap_stop {"source_stop"} else {"source_target"}}
        } else {
            let range = bar.low..=bar.high;
            let stop = range.contains(&bracket.stop);
            let target = range.contains(&bracket.target);
            let profitable = match (stop, target) {
                (false, false) => return Ok(None),
                (false, true) => true,
                (true, false) => false,
                (true, true) => {
                    let up = bar.high - bar.open;
                    let down = bar.open - bar.low;
                    if up == down { return Err(invalid("source_execution_ambiguous_ohlc_path")); }
                    (up < down) == (bracket.owner.side == Side::Long)
                }
            };
            Fill {price:if profitable {bracket.target} else {bracket.stop},time:bar.end,
                reason:if profitable {"source_target"} else {"source_stop"}}
        };
        self.bracket = None;
        Ok(Some(fill))
    }

    pub(super) fn close(&mut self, position: Option<Position>, bar: Bar) -> Result<Decision> {
        let (entry, atr) = self.update(bar)?;
        let entry = entry.filter(|side| position.is_none_or(|position| position.side != *side));
        let projected = position.zip(atr).map(|(owner, atr)| Bracket {
            owner, effective_at:bar.end,
            stop:owner.price-owner.side.direction()*atr*1.2,
            target:owner.price+owner.side.direction()*atr*1.6,
        });
        let mut decision = Decision { entry, exit:None, bracket:projected };
        if let Some(bracket) = projected {
            let direction = bracket.owner.side.direction();
            let stop = (bar.close - bracket.stop) * direction <= 0.0;
            let target = (bar.close - bracket.target) * direction >= 0.0;
            if stop || target {
                decision.bracket = None;
                if entry.is_none() {
                    decision.exit = Some(Fill {price:bar.close,time:bar.end,
                        reason:if stop {"source_stop"} else {"source_target"}});
                }
            }
        }
        Ok(decision)
    }

    pub(super) fn after_close(&mut self, position: Option<Position>, decision: Decision) {
        self.bracket = decision.bracket.filter(|bracket| position.is_some_and(|position| {
            position.entered == bracket.owner.entered && position.side == bracket.owner.side
        }));
    }
}
