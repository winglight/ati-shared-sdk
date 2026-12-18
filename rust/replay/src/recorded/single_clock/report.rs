use std::{
    collections::BTreeMap, fs::File, io::{BufWriter, Write}, path::Path,
};

use chrono::DateTime;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid, json_line, plan::{POINT_VALUE, TICK_SIZE, Task}};

use super::{
    Execution, FillModel, Manifest, SignalTraceTask, lifecycle::{EntryPriceBounds, Events}, research_session, session, timeframe_width,
    super::{
        Bar, Display, ReportInput, ReportReplay, ReportSpec,
        account::{AccountReceipt, utc_clock},
        ledger::{ReportExecution, ReportFacts},
        portfolio::{HardLimits, account_risk::Rules as AccountRules},
        studio::{EntryRejection, SignalSummary, SingleClockReport, Sources, prop, shadow, trace},
    },
};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Plan {
    schema: String,
    kind: String,
    pub(super) run_id: String,
    pub(super) input_start: Option<i64>,
    pub(in crate::recorded) request: Value,
    request_identity: Option<Value>,
    pub(super) risk_spec: Option<Value>,
    #[serde(skip)]
    pub(super) research_session: Option<research_session::Plan>,
    #[serde(skip)]
    pub(super) cash_feature_calendar: Option<super::cash_features::Calendar>,
    #[serde(skip)]
    pub(super) account_rules: Option<AccountRules>,
    #[serde(skip)]
    pub(super) exposure_limits: HardLimits,
    #[serde(skip)]
    pub(super) session_policy: Option<session::Policies>,
    #[serde(skip)]
    pub(super) entry_price_bounds: Option<EntryPriceBounds>,
    #[serde(skip)]
    pub(super) entry_geometry: bool,
    #[serde(skip)]
    pub(in crate::recorded) minute_matching: bool,
    #[serde(skip)]
    pub(super) opening_range: Option<super::opening_range::Protection>,
    #[serde(skip)]
    pub(super) same_open_reentry: bool,
    #[serde(skip)]
    pub(super) entry_capacity: Option<super::lifecycle::capacity::CapacitySpec>,
    #[serde(skip)]
    pub(super) cash_session: Option<super::cash_session::Schedule>,
    #[serde(skip)]
    pub(super) next_open_schedule: Option<super::next_open::Schedule>,
    #[serde(skip)]
    pub(in crate::recorded) daily_clock_owner: Option<super::daily_clock::Owner>,
    #[serde(skip)]
    observed_bar_day_policy_hash: Option<String>,
    #[serde(skip)]
    fixed_risk_calendar: Option<session::FixedCalendar>,
    #[serde(skip)]
    entry_day_calendars: Option<super::entry_budget::DayCalendars>,
    #[serde(skip)]
    pub(super) entry_budget: Option<super::entry_budget::Policy>,
    #[serde(skip)]
    pub(super) market_close_clocks: Option<super::market_close::Rules>,
    #[serde(skip)]
    account_configuration: Option<Value>,
    chart: Option<Chart>,
    #[serde(skip)]
    pub(in crate::recorded) width: i64,
    #[serde(skip)]
    backtest_metadata: Option<Value>,
    #[serde(skip)]
    pub(in crate::recorded) execution: Execution,
    #[serde(skip)]
    pub(super) perpetual_replay: Option<super::crypto::PerpetualReplay>,
    #[serde(skip)]
    instrument: Option<Instrument>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Instrument {
    symbol: String,
    point_value: f64,
    tick_size: f64,
    fee_per_fill: f64,
    fee_per_contract: Option<f64>,
    asset_class: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Chart {
    pub(in crate::recorded) points: usize,
    pub(in crate::recorded) window_ends: Vec<i64>,
    pub(in crate::recorded) estimated_bars: usize,
}

fn mnq_commission(execution: &Value, quantity: f64) -> Result<f64> {
    if !execution["commissionPerContract"].is_null() {
        let rate = execution["commissionPerContract"].as_f64().filter(|value| value.is_finite())
            .ok_or_else(|| invalid("RUST_STUDIO_COMMISSION_INVALID"))?;
        return Ok(quantity * rate.max(0.0));
    }
    if let Some(profile) = execution["feeProfileId"].as_str().filter(|profile| !profile.is_empty()) {
        let cents = match profile {
            "fee_profile.ibkr_default.v1" => 62.0,
            "fee_profile.ibkr_default.v2" | "fee_profile.topstepx.2026_07_20"
                | "fee_profile.topstepx_index_futures.2026_08_02" => 61.0,
            _ => return Err(invalid("RUST_STUDIO_FEE_PROFILE_UNSUPPORTED")),
        };
        return Ok(quantity * cents / 100.0);
    }
    let model = execution["commissionModel"].as_str().unwrap_or_default().trim().to_ascii_lowercase();
    let rate = match model.as_str() {
        "" | "none" | "zero" | "no_commission" => 0.0,
        "ibkr" | "ibkr_default" | "interactive_brokers" => 0.62,
        _ => model.strip_prefix("fixed:").and_then(|value| value.trim().parse::<f64>().ok())
            .filter(|value| value.is_finite()).ok_or_else(|| invalid("RUST_STUDIO_COMMISSION_MODEL_UNSUPPORTED"))?,
    };
    Ok(quantity * rate.max(0.0))
}

impl Plan {
    pub(super) fn load(path: &Path) -> Result<Self> {
        let plan: Self = serde_json::from_slice(&std::fs::read(path)?)?;
        plan.validate(false, false, None)
    }

    pub(in crate::recorded) fn prepared(
        kind: String, run_id: String, request: Value, request_identity: Option<Value>,
        risk_spec: Option<Value>, chart: Option<Chart>, backtest_metadata: Option<Value>, instrument: Option<Instrument>,
        account_configuration: Option<Value>, fixed_risk_calendar: Option<session::FixedCalendar>,
        entry_day_calendars: Option<super::entry_budget::DayCalendars>,
        market_close_clocks: Option<super::market_close::Rules>,
        cash_session_closes: Option<Vec<i64>>, cash_feature_calendar: Option<Vec<(i64,i64)>>,
        daily_clock_owner: Option<super::daily_clock::Owner>, observed_bar_day_policy_hash: Option<String>, admission: bool,
        source: Option<&super::source_pine::Contract>,
    ) -> Result<Self> {
        let cash_session = cash_session_closes.map(|closes| {
            let end = DateTime::parse_from_rfc3339(request["endTime"].as_str()
                .ok_or_else(||invalid("missing cash session request end"))?)?.timestamp();
            super::cash_session::Schedule::compile(closes, end)
        }).transpose()?;
        Self {
            schema: "ati-local-single-clock-studio.v1".into(), kind, run_id, input_start: None,
            request, request_identity, risk_spec, chart, backtest_metadata, instrument, width: 0, execution: Execution::default(),
            perpetual_replay: None,
            account_rules: None, account_configuration, research_session:None,
            cash_feature_calendar:cash_feature_calendar.map(super::cash_features::Calendar::compile).transpose()?,
            exposure_limits: HardLimits::default(), session_policy: None,
            entry_price_bounds: None,
            entry_geometry: false, minute_matching: false, opening_range: None,
            same_open_reentry: false, entry_capacity: None, cash_session,
            next_open_schedule: None, daily_clock_owner, observed_bar_day_policy_hash,
            fixed_risk_calendar, entry_day_calendars, entry_budget: None, market_close_clocks,
        }.validate(true, admission, source)
    }

    fn validate(mut self, prepared: bool, admission: bool, source: Option<&super::source_pine::Contract>) -> Result<Self> {
        let plan = &self;
        let task = plan.task()?;
        let request = &plan.request;
        let timeframe = request["timeframe"].as_str().ok_or_else(|| invalid("missing Studio timeframe"))?;
        let width = timeframe_width(timeframe).ok_or_else(|| invalid("unsupported single-clock Studio timeframe"))?;
        let simulation = matches!(task, Task::Simulation);
        let execution = &request["execution"];
        let symbol = request["symbols"][0].as_str().ok_or_else(|| invalid("missing Studio instrument"))?;
        let crypto_market = super::crypto::Market::compile(&execution["cryptoMarket"], execution, symbol)?;
        let perpetual_replay = if crypto_market.is_some_and(|market|market.perpetual) {
            Some(super::crypto::PerpetualReplay::compile(request, &execution["cryptoMarket"], width)?)
        } else if !execution["cryptoPerpetualReplay"].is_null() {
            return Err(invalid("perpetual replay evidence was supplied for a different market"));
        } else { None };
        let stock = self.instrument.as_ref().is_some_and(|instrument|instrument.asset_class.as_deref()==Some("STK"));
        let (point_value, tick_size) = match &self.instrument {
            Some(instrument) if instrument.symbol == symbol
                && instrument.point_value.is_finite() && instrument.point_value > 0.0
                && instrument.tick_size.is_finite() && instrument.tick_size > 0.0
                && (instrument.asset_class.is_none() && crypto_market.is_none() || stock && instrument.point_value == 1.0
                    || crypto_market.is_some_and(|market| instrument.point_value == market.multiplier
                        && instrument.asset_class.as_deref() == Some(if market.perpetual { "CRYPTO_PERPETUAL" } else { "CRYPTO_SPOT" })))
                && instrument.fee_per_fill.is_finite() && instrument.fee_per_fill >= 0.0 => {
                (instrument.point_value, instrument.tick_size)
            }
            None if symbol == "MNQ" => (POINT_VALUE,TICK_SIZE),
            _ => return Err(invalid("missing or invalid frozen Studio instrument economics")),
        };
        let account_rules = plan.risk_spec.as_ref().filter(|spec| spec["enabled"] != false)
            .map(|spec| AccountRules::from_effective(spec, execution["initialCash"].as_f64().unwrap_or_default()))
            .transpose()?.flatten();
        let valid_risk_version = |spec: &Value| matches!(spec["schemaVersion"].as_str(),
            Some("strategy-risk-runtime.v3" | "effective-risk-runtime.v3"));
        let observed = &execution["researchObservedBarPolicy"];
        if !observed.is_null() {
            if request["workerContext"]["__cloudStudyDataPolicy__"] != "OBSERVED_SOURCE_BARS_V1"
                || observed["schemaVersion"] != "research-observed-bar-days.v1"
                || observed["timezone"].as_str().is_none_or(|zone| zone.parse::<chrono_tz::Tz>().is_err())
                || self.observed_bar_day_policy_hash.as_ref().is_none_or(|hash| {
                    hash.len() != 64 || !hash.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                }) && !admission
                || !admission && execution["researchSessionWindows"].as_array().is_none_or(Vec::is_empty)
            {
                return Err(invalid("observed_bar_days_prepared_binding_mismatch"));
            }
        } else if self.observed_bar_day_policy_hash.is_some() {
            return Err(invalid("observed_bar_days_prepared_binding_mismatch"));
        }
        let session_policy = session::Policies::compile(execution, plan.risk_spec.as_ref(), plan.fixed_risk_calendar.as_ref(),
            symbol, width, admission)?;
        let exposure_limits = if execution["hardLimits"].is_null() { HardLimits::default() } else {
            let mut limits = execution["hardLimits"].as_object().cloned().ok_or_else(|| invalid("invalid frozen execution limits"))?;
            for field in ["rthOnly","overnightAllowed"] {
                if limits.remove(field).is_some_and(|value|!value.is_null() && !value.is_boolean()) {
                    return Err(invalid("invalid frozen session exposure rule"));
                }
            }
            if let Some(fraction) = limits.remove("maxDailyLossFraction").filter(|value| !value.is_null()) {
                if fraction.as_f64().is_none_or(|fraction| fraction <= 0.0 || fraction > 1.0) || account_rules.is_none() {
                    return Err(invalid("frozen daily loss fraction has no valid account binding"));
                }
            }
            let exposure_limits: HardLimits = serde_json::from_value(Value::Object(limits))?;
            if !exposure_limits.valid() { return Err(invalid("invalid frozen exposure limit")); }
            exposure_limits
        };
        let fill = &execution["fillModel"];
        let fill = match (simulation, fill) {
            (true, value) if value == "next_bar_open" => FillModel::NextOpen,
            (true, value) if value == "bar_close" => FillModel::BarClose,
            (false, value) if value["type"] == "next_bar_open" && value.as_object().is_some_and(|keys| {
                keys.keys().all(|key| matches!(key.as_str(), "type" | "sameOpenReentry"))
                    && value.get("sameOpenReentry").is_none_or(Value::is_boolean)
            }) => FillModel::NextOpen,
            (false, value) if value == &json!({"type":"bar_close"}) || value == &json!({"type":"bar_close","sameOpenReentry":false}) => FillModel::BarClose,
            _ => return Err(invalid("unsupported single-clock Studio fill model")),
        };
        let same_open_reentry = if simulation { execution["sameOpenReentry"] == true } else {
            execution["fillModel"]["sameOpenReentry"] == true
        };
        if let Some(clock) = execution.get("dailyExecutionClock").filter(|clock| !clock.is_null()) {
            if timeframe != "1d" || request["symbols"] != json!([symbol]) {
                return Err(invalid("daily_clock_requires_single_daily_instrument"));
            }
            if !matches!(fill, FillModel::NextOpen) {
                return Err(invalid("daily_clock_only_market_next_open_supported"));
            }
            if clock["schemaVersion"] != "daily-execution-clock.v1"
                || clock.as_object().is_none_or(|fields| fields.len() != 3)
                || clock["ownerRef"].as_str().is_none_or(str::is_empty)
                || clock["sourceVersionId"].as_str().is_none_or(str::is_empty)
            {
                return Err(invalid("daily_clock_owner_receipt_mismatch"));
            }
            if let Some(owner) = &self.daily_clock_owner {
                owner.validate(clock)?;
            } else if !admission {
                return Err(invalid("daily_clock_owner_receipt_mismatch"));
            }
            if !execution["strategySessionClose"].is_null() {
                return Err(invalid("daily_clock_unsupported_intraday_session_close_requires_execution_minutes"));
            }
            if execution["hardLimits"]["overnightAllowed"] == false || execution["hardLimits"]["rthOnly"] == true {
                return Err(invalid("daily_clock_unsupported_intraday_session_limits_requires_execution_minutes"));
            }
            if let Some(spec) = &self.risk_spec && spec["enabled"] != false {
                for rule in spec["rules"].as_object().into_iter().flat_map(|groups| groups.values())
                    .flat_map(|rules| rules.as_array().into_iter().flatten()).filter(|rule| rule["enabled"] != false)
                {
                    if let Some(kind @ ("no_overnight_positions" | "market_close_protection" | "max_position_age")) =
                        rule["type"].as_str().or_else(|| rule["ruleType"].as_str())
                    {
                        return Err(invalid(&format!("daily_clock_unsupported_intraday_{kind}_requires_execution_minutes")));
                    }
                }
            }
        } else if self.daily_clock_owner.is_some() {
            return Err(invalid("daily_clock_owner_receipt_mismatch"));
        }
        let cash_session = execution["cashSessionHold"] == "next_cash_close_next_open.v1";
        if cash_session != plan.cash_session.is_some() || cash_session && (!same_open_reentry || width != 60
            || execution["flattenAtEnd"] != false || !execution["strategyNextOpenSchedule"].is_null()
            || !execution["strategySessionClose"].is_null()
            || execution["maxHoldingBars"].as_u64().is_some_and(|bars|bars > 0)) {
            return Err(invalid("invalid cash session hold configuration"));
        }
        if same_open_reentry && !matches!(fill, FillModel::NextOpen) {
            return Err(invalid("sameOpenReentry requires next-open market fills"));
        }
        if !execution["strategySessionEntryLimit"].is_null() && !matches!(fill, FillModel::NextOpen) {
            return Err(invalid("source session limit requires single-position next_bar_open"));
        }
        let entry_price_bounds = EntryPriceBounds::compile(&execution["strategyEntryPriceBounds"])?;
        if entry_price_bounds.is_some() && !matches!(fill, FillModel::NextOpen) {
            return Err(invalid("strategy entry price bounds require next-open market fills"));
        }
        let geometry = &execution["strategyEntryGeometry"];
        let entry_geometry = !geometry.is_null();
        let minute_matching = geometry["matchingTimeframe"] == "1m";
        let opening_range = super::opening_range::Protection::compile(&geometry["openingRangeProtection"])?;
        let geometry_contract = if let Some(range) = geometry.get("openingRangeProtection").filter(|_| opening_range.is_some()) {
            json!({"schemaVersion":"strategy-entry-geometry.v1","invalidGeometryPolicy":"skip_before_fill","openingRangeProtection":range})
        } else if minute_matching {
            json!({"schemaVersion":"strategy-entry-geometry.v1","invalidGeometryPolicy":"skip_before_fill","matchingTimeframe":"1m"})
        } else {
            json!({"schemaVersion":"strategy-entry-geometry.v1","invalidGeometryPolicy":"skip_before_fill"})
        };
        if entry_geometry && (!matches!(fill, FillModel::NextOpen)
            || geometry != &geometry_contract) {
            return Err(invalid("unsupported strategy entry geometry"));
        }
        let next_open_schedule = super::next_open::Schedule::compile(&execution["strategyNextOpenSchedule"],request,symbol)?;
        if next_open_schedule.is_some() && !matches!(fill, FillModel::NextOpen) {
            return Err(invalid("unsupported frozen next-open schedule"));
        }
        let exit_engine = &request["exitEngine"];
        let initial_cash = execution["initialCash"].as_f64()
            .filter(|cash| cash.is_finite() && *cash > 0.0).ok_or_else(|| invalid("RUST_STUDIO_CASH_INVALID"))?;
        let research_session = research_session::Plan::compile(request, plan.risk_spec.as_ref(), width, initial_cash)?;
        let slippage = &execution["slippageModel"];
        let slippage_ticks = slippage["ticks"].as_f64().filter(|ticks| ticks.is_finite() && *ticks >= 0.0)
            .filter(|_| slippage["type"] == "fixed_ticks" && slippage["tickSize"].as_f64() == Some(tick_size))
            .ok_or_else(|| invalid("RUST_STUDIO_SLIPPAGE_UNSUPPORTED"))?;
        let valid_quantity = |value: &Value|value.as_f64()
            .filter(|value| *value > 0.0 && value.is_finite() && (stock || value.fract() == 0.0))
            .ok_or_else(||invalid(if stock {"RUST_STUDIO_STOCK_QUANTITY_INVALID"} else {"RUST_STUDIO_FUTURES_QUANTITY_INVALID"}));
        let default_quantity = match crypto_market {
            Some(spot) => spot.quantity,
            None => valid_quantity(&execution["defaultQuantity"])?,
        };
        let sizing = if crypto_market.is_some() { super::sizing::Sizing::Fixed(default_quantity) }
            else { super::sizing::Sizing::compile(&execution["researchQuantity"], stock)? };
        let quantity = sizing.signal_quantity().unwrap_or(default_quantity);
        let multiplier = if simulation {
            execution["commissionMultiplier"].as_f64().filter(|value| (1.0..=10.0).contains(value))
                .ok_or_else(|| invalid("RUST_STUDIO_COMMISSION_MULTIPLIER_INVALID"))?
        } else {
            1.0
        };
        let commission = match &self.instrument {
            Some(instrument) => instrument.fee_per_fill,
            None => mnq_commission(execution, quantity)?,
        };
        let stock_fees = if let Some(market) = crypto_market {
            let currency = execution["currency"].as_str().unwrap_or_default().to_ascii_lowercase();
            let kind = if market.perpetual { "perpetual" } else { "spot" };
            if execution["feeProfileId"] != format!("fee_profile.crypto_{kind}_{currency}_dev_25bp.v1")
                || !execution["commissionPerContract"].is_null() || !matches!(currency.as_str(), "usdc" | "usdt")
            {
                return Err(invalid("unsupported crypto research fee profile"));
            }
            Some(super::stock_fee::StockFees::Notional { rate: 0.0025 * multiplier, point_value })
        } else { stock.then(|| super::stock_fee::StockFees::compile(execution, multiplier)).transpose()? };
        let round_trip_fee = stock_fees.map_or((commission * multiplier) * 2.0,
            |fees|fees.round_trip(quantity,None,None));
        let unit_fee = match &self.instrument {
            Some(instrument) => instrument.fee_per_contract.filter(|unit| unit.is_finite() && *unit >= 0.0
                && (*unit * quantity - instrument.fee_per_fill).abs() <= 1e-9),
            None => Some(mnq_commission(execution, 1.0)?),
        };
        let slice_fee_per_contract = unit_fee.map(|fee| fee * multiplier);
        let sized_contract_fee = if sizing.varies_at_fill() && !stock {
            Some(super::ContractFee {
                per_unit: unit_fee.ok_or_else(|| invalid("frozen Studio sizing requires linear contract fees"))?,
                multiplier,
                versioned: execution["commissionPerContract"].is_null()
                    && execution["feeProfileId"].as_str().is_some_and(|profile| !profile.is_empty()),
            })
        } else { None };
        if !round_trip_fee.is_finite() {
            return Err(invalid("RUST_STUDIO_COMMISSION_INVALID"));
        }
        let max_holding_bars = if execution["maxHoldingBars"].is_null() {
            0
        } else {
            execution["maxHoldingBars"].as_u64().ok_or_else(|| invalid("RUST_STUDIO_MAX_HOLDING_BARS_INVALID"))?
        };
        let supported_exit = match exit_engine["source"].as_str() {
            Some("spec") => exit_engine["scenarioType"].is_null() && exit_engine["scenarioParams"].is_null()
                && (exit_engine["compiledSpec"].is_null() || exit_engine["compiledSpec"].is_object()),
            Some("strategy_signal") => exit_engine["scenarioType"] == "strategy_signal" && exit_engine["scenarioParams"].is_null(),
            Some("scenario") => matches!(exit_engine["scenarioType"].as_str(),Some("fixed" | "atr" | "trail_atr"))
                && exit_engine["scenarioParams"].is_object() && exit_engine["compiledSpec"].is_object(),
            _ => false,
        };
        if !(simulation && exit_engine.is_null()) && (!supported_exit || exit_engine["evaluationFrequency"] != "on_bar_close"
            || !matches!(exit_engine["overrideId"], Value::Null | Value::String(_))) {
            return Err(invalid("RUST_STUDIO_EXIT_ENGINE_OVERRIDE_UNSUPPORTED"));
        }
        let template_exit = &request["taskTemplateSnapshot"]["eeSpec"];
        if request["overrideTaskTemplateSpecs"] == true && !template_exit.is_null()
            && (exit_engine["source"] != "spec" || &exit_engine["compiledSpec"] != template_exit)
        {
            return Err(invalid("RUST_STUDIO_EXIT_ENGINE_OVERRIDE_UNSUPPORTED"));
        }
        let timeframes = &request["timeframes"];
        let valid_frames = timeframes == &json!([timeframe]) || prepared && timeframes.as_array().is_some_and(|frames| {
            frames.iter().any(|frame| frame == timeframe)
                && frames.iter().all(|frame| frame.as_str().and_then(timeframe_width).is_some())
        });
        let prop_template = request["taskTemplateId"] == prop::TEMPLATE
            && request["taskTemplateSnapshot"]["category"] == "prop_firm"
            && request["taskTemplateSnapshot"]["templateId"] == request["taskTemplateId"]
            && request["taskTemplateSnapshot"]["templateHash"] == request["taskTemplateHash"]
            && request["taskTemplateSnapshot"]["riskSpec"].is_object()
            && execution["entryCapacitySpec"].is_null();
        let valid_symbols = request["symbols"] == json!([symbol]) || prepared && request["symbols"].as_array()
            .is_some_and(|symbols| symbols.iter().all(|value| value.as_str().is_some_and(|s| !s.trim().is_empty())));
        let adjustment_view = &request["marketDataAdjustmentView"];
        // Prepared Studio sources apply split factors only to equities and ETFs.
        // Keep the requested view in the report identity, including for legacy Futures Audits.
        // The simulation request schema uses the prepared market-data pipeline implicitly.
        let data_source = &request["dataSource"];
        let prepared_market_source = prepared
            && (data_source["type"] == "market_data_service" || simulation && data_source.is_null());
        let valid_source_metadata = |key: &str| {
            if !prepared_market_source {
                return false;
            }
            let value = &execution[key];
            match key {
                "sourceIdentityObservation" => value["schemaVersion"] == "original-audit-source-observation.v1",
                "legacyCatalogSourcePin" => value["schemaVersion"] == "original-audit-legacy-catalog-source-pin.v1",
                "sourceIdentityPolicy" => value["schemaVersion"] == "original-audit-source-policy.v1"
                    && value["mode"] == "CURRENT_READABLE_SOURCE_V1",
                "accountProfileRef" => value == &request["taskTemplateId"],
                "researchEvaluationWindow" => {
                    if value["stageKey"] != "R05" {
                        return false;
                    }
                    // Replay the authorized source prefix for state, but measure only the frozen score window.
                    // Only a validated source owner carries these bounds, never request metadata alone.
                    if let Some((origin, start, end)) = source.and_then(super::source_pine::Contract::score_bounds) {
                        let clock = super::source_score::clock;
                        return clock(&request["startTime"]).ok() == Some(origin)
                            && clock(&request["endTime"]).ok() == Some(end)
                            && clock(&value["startTime"]).ok() == Some(start)
                            && clock(&value["endTime"]).ok() == Some(end);
                    }
                    let time = |field: &Value| field.as_str().and_then(|stamp| DateTime::parse_from_rfc3339(stamp).ok());
                    ["startTime", "endTime"].into_iter().all(|bound| {
                        time(&value[bound]).is_some_and(|stamp| time(&request[bound]) == Some(stamp))
                    })
                }
                _ => false,
            }
        };
        let valid_adjustment = adjustment_view.is_null() || adjustment_view == "raw"
            || (prepared_market_source || stock) && matches!(adjustment_view.as_str(), Some("qfq_split" | "hfq_split"));
        // These fields identify frozen inputs and cost-stress trials. Replay uses
        // the validated commission, fill and slippage parameters themselves.
        let valid_audit_metadata = ["executionProfileId", "fillProfileId", "costStressProfileName"]
            .iter().all(|key| execution[*key].is_null()
                || execution[*key].as_str().is_some_and(|value| !value.trim().is_empty()))
            && (execution["executionContractHash"].is_null()
                || execution["executionContractHash"].as_str().is_some_and(|value|
                    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())));
        if plan.schema != "ati-local-single-clock-studio.v1" || plan.run_id.is_empty()
            || !valid_symbols || !valid_frames || !valid_adjustment || !valid_audit_metadata
            || !execution["flattenAtEnd"].is_null() && !execution["flattenAtEnd"].is_boolean()
            || !(crypto_market.is_some() || execution["currency"].is_null() || execution["currency"] == "USD")
            || request["taskTemplateId"] != "run_template.default" && !prop_template
                && !(stock && request["taskTemplateId"] == "run_template.alpaca_us_equity_paper")
            || execution.as_object().is_none_or(|object| object.keys().any(|key| !matches!(key.as_str(),
                "initialCash" | "defaultQuantity" | "currency" | "commissionModel" | "feeProfileId" | "cryptoMarket" | "cryptoPerpetualReplay" |
                "slippageModel" | "fillModel" | "allowPyramiding" | "flattenAtEnd" | "maxHoldingBars" |
                "slippageTicks" | "commissionMultiplier" | "commissionPerContract" | "hardLimits" |
                "strategySessionClose" | "noOvernightSessionWindows" | "noOvernightSessionProfile" | "marketSession" |
                "strategyEntryPriceBounds" | "strategyEntryGeometry" | "strategyNextOpenSchedule" |
                "strategyEntryCountLimit" | "strategySessionEntryLimit" | "sameOpenReentry" | "cashSessionHold" | "entryCapacitySpec"
                | "researchSessionWindows" | "researchBarCoveragePolicy" | "researchQuantity" | "dailyExecutionClock" | "researchObservedBarPolicy"
                | "sourceExecutionContract" | "sourceExecutionHistoryBinding" | "sourceExecutionFeeOverride" | "sourceScoringContract"
                | "sourceScoreCalendar" | "sourceSelectionBinding" | "researchDataWindow" | "researchSourceBarCoverage"
                | "researchDatasetRoles" | "researchContextHistoryRequirements" | "researchContextSourceWindows"
                | "researchContextReadWindows" | "researchContextEvaluationStartTime"
            ) && !execution[key].is_null()
                && !(prepared && matches!(key.as_str(), "executionContractHash" | "executionProfileId"
                    | "fillProfileId" | "costStressProfileName"))
                && !valid_source_metadata(key)
                && (request["unifiedRuntimeShadow"].is_null()
                    || !matches!(key.as_str(), "costProfileId" | "fillProfileId" | "executionProfileId"))))
            || !matches!(execution["allowPyramiding"], Value::Bool(_) | Value::Null)
            // Ordinary historical admission still checks flat or paired entry eligibility.
            || execution["allowPyramiding"] == true && (simulation
                || execution["fillModel"]["sameOpenReentry"] == true
                || !execution["entryCapacitySpec"].is_null())
        {
            return Err(invalid("unsupported single-clock Studio request"));
        }
        if simulation {
            if ["mlDecisionOverlay", "mlSignalScoreOverlay", "mlTargetPositionOverlay"]
                .iter().any(|field| !request[*field].is_null())
            {
                return Err(invalid("RUST_STUDIO_SIMULATION_ML_OVERLAY_UNSUPPORTED"));
            }
            if (!prepared && plan.input_start.is_none()) || plan.chart.is_some()
                || plan.backtest_metadata.is_some()
                || plan.risk_spec.as_ref().is_none_or(|spec| !valid_risk_version(spec))
                || request["template"]["templateIds"].as_array().is_none_or(|ids| {
                    ids.is_empty() || ids.iter().any(|id| !id.as_str().is_some_and(|id| !id.trim().is_empty()))
                })
                || request["template"]["parameterSweep"]["enabled"] == true
                || request["template"]["parameterSweep"]["candidates"].as_array().is_some_and(|candidates| !candidates.is_empty())
                || request["candidateLedgerCapture"]["enabled"] == true
                || !matches!(request["optimizationObjective"].as_str(),
                    Some("balanced_activity" | "increase_trade_count" | "decrease_trade_count"
                        | "optimize_ee_rules" | "optimize_risk_rules" | "optimize_order_rules"))
                    && !(prop_template && request["optimizationObjective"] == prop::OBJECTIVE)
                || (account_rules.is_some() || !request["accountRiskSpec"].is_null())
                    && plan.account_configuration.as_ref().is_none_or(|configuration| {
                    plan.risk_spec.as_ref() != configuration.get("riskSpec")
                        || configuration["initialCash"] != execution["initialCash"]
                        || configuration["replayTimeframe"] != request["timeframe"]
                        || configuration["sessionTimezone"] != "America/Chicago"
                        || configuration["sessionReopenTime"] != "17:00"
                })
            {
                return Err(invalid("unsupported single-clock Studio simulation configuration"));
            }
        } else if plan.input_start.is_some()
            || !request["risk"]["spec"].is_null() && plan.risk_spec.as_ref().is_none_or(|spec|spec["schemaVersion"] != "effective-risk-runtime.v3")
            || !matches!((request["risk"]["mode"].as_str(), request["risk"]["enabled"].as_bool()),
                (Some("disabled"), Some(false)) | (Some("strategy_spec"), Some(true)) | (Some("task_template"), Some(true)))
            || plan.risk_spec.as_ref().is_some_and(|spec| !valid_risk_version(spec))
            || (prepared && !plan.risk_enabled() && account_rules.is_none() && plan.risk_spec.is_some())
            || (prepared && plan.risk_enabled() && plan.risk_spec.is_none())
            || request["parameters"]["workflowVariables"].as_object().is_none_or(|variables| {
                variables.keys().any(|key| key.starts_with("__") || matches!(key.as_str(),
                    "contractIdentity" | "contract" | "eventTimestamp" | "timestamp" | "triggerTimeframe"
                    | "marketRegimeCheckpoints" | "stateMachineCheckpoints" | "stateMachinePreviousRows"))
            })
            || request["parameters"]["strategyInputs"].as_object().is_none()
        {
            return Err(invalid("unsupported single-clock Studio backtest configuration"));
        }
        // Simulation's implicit workflow exit engine has no task-local holding rule.
        let max_holding_bars = if simulation && exit_engine.is_null() { 0 } else { max_holding_bars };
        let entry_capacity = super::lifecycle::capacity::CapacitySpec::compile(&execution["entryCapacitySpec"],quantity)?;
        if minute_matching && (timeframe != "5m" || account_rules.is_some() || entry_capacity.is_some()
            || same_open_reentry || plan.daily_clock_owner.is_some() || source.is_some() || plan.cash_session.is_some()
            || next_open_schedule.is_some() || max_holding_bars != 0 || execution["flattenAtEnd"] != false
            || execution["strategySessionClose"]["liquidationPricePolicy"] != "deadline_bar_close"
            || execution["allowPyramiding"] == true || execution["sharedAccountReplay"] == true
            || request["candidateLedgerCapture"]["enabled"] == true
            || ["unifiedRuntimeShadow", "mlDecisionOverlay", "mlSignalScoreOverlay", "mlTargetPositionOverlay"]
                .into_iter().any(|key| !request[key].is_null())) {
            return Err(invalid("minute_matching_requires_single_5m_next_open_with_exact_session_close"));
        }
        if opening_range.is_some() && (timeframe != "1m" || account_rules.is_some() || entry_capacity.is_some()
            || same_open_reentry || plan.daily_clock_owner.is_some() || source.is_some() || plan.cash_session.is_some()
            || next_open_schedule.is_some() || max_holding_bars != 0 || perpetual_replay.is_some()
            || execution["allowPyramiding"] == true || execution["sharedAccountReplay"] == true
            || request["candidateLedgerCapture"]["enabled"] == true
            || ["unifiedRuntimeShadow", "mlDecisionOverlay", "mlSignalScoreOverlay", "mlTargetPositionOverlay"]
                .into_iter().any(|key| !request[key].is_null())) {
            return Err(invalid("opening_range_protection_requires_single_1m_next_open"));
        }
        self.width = width;
        self.perpetual_replay = perpetual_replay;
        self.research_session = research_session;
        self.account_rules = account_rules;
        self.exposure_limits = exposure_limits;
        self.session_policy = session_policy;
        self.entry_price_bounds = entry_price_bounds;
        self.entry_geometry = entry_geometry;
        self.minute_matching = minute_matching;
        self.opening_range = opening_range;
        self.same_open_reentry = same_open_reentry;
        self.entry_capacity = entry_capacity;
        self.next_open_schedule = next_open_schedule;
        self.entry_budget = super::entry_budget::Policy::compile(&self.request, self.entry_day_calendars.as_ref())?;
        self.execution = Execution { initial_cash, slippage_ticks, quantity, sizing, point_value, tick_size, round_trip_fee,
            slice_fee_per_contract, sized_contract_fee, stock_fees, crypto_market, max_holding_bars, fill };
        Ok(self)
    }

    pub(in crate::recorded) fn task(&self) -> Result<Task> {
        Task::parse(&self.kind)
    }

    pub(in crate::recorded) fn check_source(&self, (symbol, timeframe): (&str, &str)) -> Result<()> {
        if self.request["timeframe"] != timeframe || self.request["symbols"][0] != symbol {
            return Err(invalid("single-clock Studio request source differs from the workflow source"));
        }
        Ok(())
    }

    pub(super) fn projected_account_requirements(&self) -> Option<Value> {
        self.account_configuration.as_ref().map(|configuration| json!({
            "configurationDigest":super::super::studio::digest(configuration),
            "rules":configuration["rules"],
        }))
    }

    pub(in crate::recorded) fn market_bar_price_tick(&self) -> f64 {
        // Consolidated stock and ETF bars include valid sub-cent executions.
        // The frozen order tick still applies to slippage and order pricing.
        if self.instrument.as_ref().is_some_and(|instrument| instrument.asset_class.as_deref() == Some("STK")) {
            0.0
        } else {
            self.execution.tick_size
        }
    }

    pub(in crate::recorded) fn risk_enabled(&self) -> bool {
        self.kind == "simulation" || self.request["risk"]["enabled"] == true
    }

    pub(in crate::recorded) fn mode(&self) -> SignalTraceTask<'_> {
        if self.kind == "simulation" {
            SignalTraceTask::Simulation { input_start: self.input_start }
        } else {
            SignalTraceTask::Backtest { run_id: &self.run_id }
        }
    }

    fn epoch(&self, field: &str) -> Result<i64> {
        let value = self.request[field].as_str().ok_or_else(|| invalid(format!("missing Studio {field}")))?;
        Ok(DateTime::parse_from_rfc3339(value)?.timestamp())
    }

    pub(super) fn window(&self, manifest: &Manifest, workflow: &Value) -> Result<(i64, i64)> {
        let start = self.epoch("startTime")?;
        let end = self.epoch("endTime")?;
        if start < manifest.score_start || end <= start || end >= manifest.end_exclusive
            || self.request["workflowId"] != workflow["workflowId"]
            || self.request["workflowSnapshot"]["workflowId"] != workflow["workflowId"]
        {
            return Err(invalid("single-clock Studio request does not bind the fixture window"));
        }
        Ok((start, end))
    }
}

pub(in crate::recorded) struct Capture<'a> {
    entry_rejections: Vec<EntryRejection>,
    session_entry_cancellations: Vec<(i64, &'static str)>,
    plan: &'a Plan,
    start: i64,
    end: i64,
    stride: usize,
    display: Option<Display>,
    chart_entry_close: Option<i64>,
    sources: Sources,
    trades: Vec<Value>,
    signals: SignalSummary,
    trace: Trace,
    stream: Option<BufWriter<File>>,
    account: Option<AccountReceipt>,
    prop_path: Option<prop::ReplayPath>,
    research_equity: Option<research_session::Book<'a>>,
    pub(super) source_accounting: Option<Value>,
    pub(super) open_entries: Vec<super::super::studio::OpenEntry>,
    pub(super) source_scoring: Option<Value>,
    backtest_signal_evidence: Option<shadow::BacktestSignalEvidence>,
}

impl<'a> Capture<'a> {
    pub(in crate::recorded) fn new(
        output: &Path, plan: &'a Plan, start: i64, end: i64, report_only: bool, trace_limit: usize,
    ) -> Result<Self> {
        let (display, stride) = if let Some(chart) = &plan.chart {
            if !(100..=50_000).contains(&chart.points) || chart.estimated_bars == 0
                || chart.window_ends.len() > chart.points / 2
                || chart.window_ends.windows(2).any(|window| window[0] >= window[1])
                || chart.window_ends.last().is_some_and(|last| *last != end)
            {
                return Err(invalid("unsupported single-clock Studio chart plan"));
            }
            (Some(Display::new(chart.points, chart.window_ends.clone())), chart.estimated_bars.div_ceil(chart.points))
        } else {
            (None, 1)
        };
        std::fs::create_dir(output)?;
        let stream = (!report_only).then(|| File::create_new(output.join("events.jsonl")).map(BufWriter::new)).transpose()?;
        Ok(Self {
            entry_rejections: Vec::new(),
            session_entry_cancellations: Vec::new(),
            plan, start, end, stride, display, stream, chart_entry_close: None,
            sources: BTreeMap::new(), trades: Vec::new(), signals: SignalSummary::default(),
            trace: Trace { limit: trace_limit, ..Trace::default() }, account: None, prop_path: None,
            research_equity: plan.research_session.as_ref().map(research_session::Book::new), source_accounting:None,
            open_entries:Vec::new(), source_scoring:None, backtest_signal_evidence:None,
        })
    }

    pub(super) fn observe(&mut self, bar: Bar, index: usize, step: Events) -> Result<()> {
        self.observe_source(bar, bar, index, step, None, None)
    }

    #[cfg(feature = "studio-script")]
    pub(super) fn observe_backtest_shadow_signals(&mut self, signals: &[Value]) -> Result<()> {
        if self.plan.kind == "backtest" && !self.plan.request["unifiedRuntimeShadow"].is_null() {
            self.backtest_signal_evidence.get_or_insert_with(shadow::BacktestSignalEvidence::new).record(signals)?;
        }
        Ok(())
    }

    pub(super) fn source_observations(&mut self, account: Option<AccountReceipt>) {
        self.account = account;
    }

    pub(super) fn observe_source(&mut self, bar: Bar, chart_bar: Bar, index: usize, step: Events,
                                 evidence: Option<Box<super::daily_clock::Evidence>>,
                                 fields: Option<Box<serde_json::Map<String, Value>>>) -> Result<()> {
        if let Some(display) = &mut self.display {
            let chart_entry = match self.plan.execution.fill {
                FillModel::NextOpen => step.filled,
                FillModel::BarClose => {
                    let prior = self.chart_entry_close.take();
                    self.chart_entry_close = step.filled.then_some(bar.end);
                    prior == Some(bar.start)
                }
            };
            display.observe_with_evidence(index, chart_bar, chart_entry, evidence, fields)?;
        }
        let (mut buys, mut sells, mut exits, mut unclassified) = (0, 0, 0, 0);
        for row in step.events {
            if row[0] == "SIGNAL" {
                match row[3].as_str() {
                    Some("BUY") => buys += 1,
                    Some("SELL") => sells += 1,
                    Some("EXIT_LONG" | "EXIT_SHORT") => exits += 1,
                    _ => unclassified += 1,
                }
            }
            self.trace.event(&self.plan.run_id, bar.end, &row)?;
            if let Some(stream) = &mut self.stream {
                json_line(stream, row)?;
            }
        }
        let source_time = if self.plan.minute_matching || self.plan.opening_range.is_some() { bar.end } else { bar.start };
        if buys + sells + exits + unclassified > 0 {
            self.signals.bars += 1;
            self.signals.first.get_or_insert(source_time);
            self.signals.last = Some(source_time);
            self.signals.buys += buys;
            self.signals.sells += sells;
            self.signals.exits += exits;
            self.signals.unclassified += unclassified;
        }
        for (occurrence, source) in step.sources {
            if self.sources.insert((source_time, occurrence), source).is_some() {
                return Err(invalid("duplicate Studio entry occurrence on the primary clock"));
            }
        }
        if let Some(book) = &mut self.research_equity {
            let mark = step.research_observation.ok_or_else(||invalid("missing research session mark"))?;
            book.observe(bar, mark, &step.trades)?;
        }
        self.trades.extend(step.trades);
        if step.prop_path.is_some() { self.prop_path = step.prop_path; }
        self.entry_rejections.extend(step.entry_rejections);
        self.session_entry_cancellations.extend(step.session_entry_cancellations);
        if step.observations.is_some() {
            self.account = step.observations;
        }
        Ok(())
    }

    pub(super) fn feature_observation(&mut self, timestamp: Option<i64>, facts: Value) -> Result<()> {
        self.trace.record(&self.plan.run_id, "FEATURE_OBSERVATION", timestamp.map(utc_clock), None, facts)
    }

    pub(super) fn computation(&mut self, facts: Value) -> Result<()> {
        let identity = ["nodeId", "computationId", "implementation", "implementationVersion", "mode"]
            .map(|key| facts[key].as_str().expect("compiled computation identity")).join("|");
        *self.trace.computation_calls.entry(identity.clone()).or_default() += 1;
        *self.trace.computation_rows.entry(identity).or_default() += facts["rowCount"].as_u64().expect("observed computation rows");
        self.trace.record(&self.plan.run_id, "COMPUTATION", None, None, facts)
    }

    pub(super) fn finish(
        mut self, mut execution: ReportExecution, workflow: Value, manifest_digest: String,
    ) -> Result<ReportInput> {
        if let Some(display) = &mut self.display {
            display.flush_window();
            let stride = if display.virtual_windows { self.stride } else { execution.bars.div_ceil(display.points).max(1) };
            let last = execution.extrema.len();
            let mut index = 0;
            execution.extrema.retain(|_| {
                index += 1;
                (index - 1) % stride == 0 || index == last
            });
        }
        if let Some(mut stream) = self.stream.take() {
            stream.flush()?;
        }
        if execution.bars == 0 || execution.exits.len() != self.trades.len() {
            return Err(invalid("incomplete single-clock Studio report facts"));
        }
        if self.account.is_some() && self.signals.buys + self.signals.sells != self.sources.len() {
            return Err(invalid("single-clock simulation has unsupported entry opportunity dispositions"));
        }
        let research_equity = self.research_equity.take().map(|book|book.finalize(self.trades.len())).transpose()?;
        let trace_limit = self.trace.limit;
        let (trace, source_digest) = self.trace.finish(&self.plan.run_id, execution.bars);
        Ok(ReportInput {
            spec: ReportSpec {
                start: self.start, end: self.end, primary_bar_seconds: self.plan.width, run_id: self.plan.run_id.clone(),
                initial_cash: self.plan.execution.initial_cash, slippage_ticks: self.plan.execution.slippage_ticks,
                quantity: self.plan.execution.quantity, round_trip_fee: self.plan.execution.round_trip_fee,
                stock_fees: self.plan.execution.stock_fees,
                crypto_market: self.plan.execution.crypto_market,
                point_value: self.plan.execution.point_value, tick_size: self.plan.execution.tick_size,
                request: Some(self.plan.request.clone()),
                request_identity: self.plan.request_identity.clone(), backtest_metadata: self.plan.backtest_metadata.clone(),
                simulation_order_reference: None,
                simulation_execution_calibration: None,
                model_report: None,
                record_account: false, trace_limit, manifest_digest, workflow,
            },
            facts: ReportFacts { schema: "ati-local-single-clock-studio.v1", execution, account: self.account },
            display: self.display,
            replay: ReportReplay::SingleClock(SingleClockReport {
                sources: self.sources, trades: self.trades, trace, signals: self.signals,
                source_digest, risk_spec: self.plan.risk_spec.clone(),
                account_configuration: self.plan.account_configuration.clone(),
                prop_path: self.prop_path,
                research_equity,
                source_accounting: self.source_accounting,
                open_entries: self.open_entries,
                source_scoring: self.source_scoring,
                backtest_signal_evidence: self.backtest_signal_evidence,
                entry_rejections: self.entry_rejections,
                session_entry_cancellations: self.session_entry_cancellations,
            }),
        })
    }
}

#[derive(Default)]
struct Trace {
    events: Vec<Value>,
    counts: BTreeMap<String, usize>,
    digest: Sha256,
    source_digest: Sha256,
    canonical_event: Vec<u8>,
    sequence: usize,
    limit: usize,
    computation_calls: BTreeMap<String, usize>,
    computation_rows: BTreeMap<String, u64>,
}

impl Trace {
    fn event(&mut self, run_id: &str, close: i64, row: &Value) -> Result<()> {
        let kind = row[0].as_str().ok_or_else(|| invalid("missing lifecycle event kind"))?;
        let at = utc_clock(row[1].as_i64().ok_or_else(|| invalid("missing lifecycle event clock"))?);
        let source = row.as_array().and_then(|values| values.last()).and_then(Value::as_str);
        if source.is_none() && kind != "NEXT_OPEN_SCHEDULE" {
            return Err(invalid("missing lifecycle source key"));
        }
        let mut facts = match kind {
            "SIGNAL" => {
                self.source_digest.update(source.expect("validated signal source").as_bytes());
                json!({"barIndex":row[2],"action":row[3],"symbol":row[4]})
            }
            "OPPORTUNITY" => json!({"positionOpen":row[2],"pendingEntry":row[3],"pendingExit":row[4],"accountAllowed":row[5]}),
            "EXECUTION_GATE" if row.as_array().is_some_and(|parts|parts.len()==5) =>
                json!({"contract":"entry_capacity.v1","reason":row[2],"occupiedEntries":row[3]}),
            "EXECUTION_GATE" => json!({"contract":"flat_no_pending.v1", "positionQuantity":row[2],
                "pendingEntry":row[3],"pendingExit":row[4]}),
            "NEXT_OPEN_SCHEDULE" => row[2].clone(),
            "STRATEGY_ENTRY_LIMIT" => json!({"reason":row[2],"maxFilledEntriesPerTradingDay":row[3]}),
            "STRATEGY_SESSION_ENTRY_LIMIT" => json!({"reason":row[2],"maxFilledEntriesPerSession":row[3]}),
            "RISK" if row[2] == false => json!({"allowed":false,"ruleId":row[3],"decision":row[4]}),
            "RISK" => json!({"allowed":row[2]}),
            "ORDER" => json!({"state":row[2],"quantity":row[3].as_f64().ok_or_else(|| invalid("missing submitted quantity"))?,"orderId":row[4]}),
            "FILL" => json!({"price":row[2],"quantity":row[3],"orderId":row[4]}),
            "ORDER_TERMINAL" => {
                let mut facts = json!({"lifecycleState":row[2],"appliedEntry":row[3],"orderId":row[5]});
                if !row[4].is_null() {
                    facts["reason"] = row[4].clone();
                }
                if row.as_array().is_some_and(|parts| parts.len() == 8) {
                    facts["entryGeometry"] = row[6].clone();
                }
                facts
            }
            "EE_DECISION" if row.as_array().is_some_and(|parts| parts.len() == 6) =>
                json!({"action":row[2],"ruleId":row[3],"price":row[4]}),
            "EE_DECISION" => json!({"action":row[2],"ruleId":row[3]}),
            "EE" | "EXIT" => json!({
                "reason":row[2],"ruleId":row[3],"price":row[4],"grossPnl":row[5],"commission":row[6],
                "netPnl":row[7],"orderId":row[8],"tradeId":row[9],"quantity":row[10],
            }),
            _ => return Err(invalid("unsupported Studio lifecycle event")),
        };
        let time = if matches!(kind, "SIGNAL" | "OPPORTUNITY" | "RISK" | "ORDER") {
            facts["sourceTimestamp"] = json!(at);
            utc_clock(close)
        } else {
            at
        };
        self.record(run_id, kind, Some(time), source, facts)
    }

    fn record(&mut self, run_id: &str, kind: &str, time: Option<String>, source: Option<&str>, facts: Value) -> Result<()> {
        self.sequence += 1;
        *self.counts.entry(kind.to_owned()).or_default() += 1;
        let event = json!({
            "sequence":self.sequence,"kind":kind,"runId":run_id,"eventTime":time,"sourceSignalKey":source,"facts":facts,
        });
        self.canonical_event.clear();
        serde_json::to_writer(&mut self.canonical_event, &event)?;
        self.canonical_event.push(b'\n');
        self.digest.update(&self.canonical_event);
        if self.events.len() < self.limit {
            self.events.push(event);
        }
        Ok(())
    }

    fn finish(self, run_id: &str, bars: usize) -> (Value, String) {
        let mut computation = trace::computation();
        computation["invocations"] = json!(self.computation_calls);
        computation["inputRows"] = json!(self.computation_rows);
        let mut trace = json!({
            "schemaVersion":"native-execution-trace.v1","runId":run_id,"coverage":"ACTUAL_SHARED_KERNEL_OBSERVATIONS",
            "observedBars":bars,"sourceWindowCompleteness":"OWNED_BY_HISTORICAL_DATA_ADMISSION","finalChunkObserved":true,
            "eventCount":self.sequence,"counts":self.counts,"computationMetrics":computation,
            "eventStreamHash":format!("{:x}",self.digest.finalize()),"limit":self.limit,
            "truncated":self.sequence>self.limit,
        });
        trace["events"] = Value::Array(self.events);
        (trace, format!("{:x}", self.source_digest.finalize()))
    }
}
