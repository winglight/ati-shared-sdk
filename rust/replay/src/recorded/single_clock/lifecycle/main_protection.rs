use std::collections::{BTreeSet, VecDeque};

use serde_json::{Value, json};

use crate::{Result, invalid};

use super::{Bar, Lot, Side, field, numeric, positive_number};

pub(super) struct Plan {
    pub(super) rule: String,
    stages: Vec<Stage>,
    retain_bars: bool,
}

struct Stage {
    id: String,
    mode: String,
    update_on: String,
    use_mfe: bool,
    threshold: f64,
    minimum_bars: u64,
    activation_impulse: Option<Impulse>,
    reference: Reference,
    buffer_atr: f64,
}

enum Reference {
    Points(f64),
    Percent(f64),
    Atr(f64),
    BarRetrace(f64, Option<Impulse>),
    Structure(usize),
    MfeRetrace(f64),
}

struct Impulse {
    range_atr: f64,
    close_location: f64,
    volume_multiple: Option<f64>,
}

impl Impulse {
    fn compile(value: &Value) -> Result<Option<Self>> {
        if value.is_null() {
            return Ok(None);
        }
        let range_atr = param(value, "minRangeAtr", 1.5)?;
        let close_location = param(value, "minCloseLocation", 0.75)?;
        if range_atr <= 0.0 || !(0.0 < close_location && close_location <= 1.0) {
            return Err(invalid("invalid staged protection impulse"));
        }
        let volume_multiple = (!value["minVolumeMultiple"].is_null())
            .then(|| positive_number(value, "minVolumeMultiple")).transpose()?;
        Ok(Some(Self { range_atr, close_location, volume_multiple }))
    }

    fn matches(&self, bar: Bar, side: Side, atr: Option<f64>, average_volume: Option<f64>) -> bool {
        let span = bar.high - bar.low;
        let favorable = (bar.close - bar.open) * side.direction() > 0.0;
        let location = if side == Side::Long { bar.close - bar.low } else { bar.high - bar.close };
        span > 0.0 && favorable && location / span >= self.close_location
            && atr.is_some_and(|atr| span >= atr * self.range_atr)
            && self.volume_multiple.is_none_or(|multiple| average_volume.is_some_and(|mean| bar.volume >= mean * multiple))
    }
}

fn param(value: &Value, name: &str, default: f64) -> Result<f64> {
    if value[name].is_null() {
        return Ok(default);
    }
    numeric(&value[name]).ok_or_else(|| invalid(format!("invalid staged protection {name}")))
}

#[derive(Default)]
pub(super) struct State {
    pub(super) active: Option<usize>,
    pub(super) price: Option<f64>,
    bars: VecDeque<Bar>,
}

impl Plan {
    pub(super) fn compile(rule: String, params: &Value) -> Result<Self> {
        let stages = params["stages"].as_array().filter(|stages| (1..=12).contains(&stages.len()))
            .ok_or_else(|| invalid("invalid staged protection plan"))?;
        let mut ids = BTreeSet::new();
        let mut compiled = Vec::<Stage>::with_capacity(stages.len());
        for stage in stages {
            let id = field(stage, "stageId")?;
            if !ids.insert(id) {
                return Err(invalid("duplicate protection stageId"));
            }
            let activation = &stage["activation"];
            let use_mfe = match activation["metric"].as_str().unwrap_or("profit_r") {
                "profit_r" => false,
                "mfe_r" => true,
                _ => return Err(invalid("invalid staged protection metric")),
            };
            let threshold = param(activation, "threshold", 0.0)?;
            let minimum_bars = if activation["minimumBars"].is_null() { 0 } else {
                activation["minimumBars"].as_u64().ok_or_else(|| invalid("invalid staged protection minimumBars"))?
            };
            let activation_impulse = Impulse::compile(&activation["impulse"])?;
            let reference = &stage["reference"];
            let distance = || positive_number(reference, "distance");
            let fraction = || -> Result<f64> {
                let value = positive_number(reference, "fraction")?;
                if value < 1.0 { Ok(value) } else { Err(invalid("invalid staged protection fraction")) }
            };
            let buffer_atr = param(reference, "bufferAtr", 0.0)?;
            let mode = field(reference, "mode")?;
            let reference = match mode {
                "fixed_points" => Reference::Points(distance()?),
                "percent" => {
                    let value = distance()?;
                    if value >= 100.0 { return Err(invalid("invalid staged protection percentage")); }
                    Reference::Percent(value)
                }
                "atr" => Reference::Atr(distance()?),
                "bar_retrace" => Reference::BarRetrace(fraction()?, Impulse::compile(&reference["impulse"])?),
                "mfe_retrace" => Reference::MfeRetrace(fraction()?),
                "structure" => Reference::Structure(reference["confirmationBars"].as_u64()
                    .filter(|width| (1..=50).contains(width)).ok_or_else(|| invalid("invalid staged protection structure width"))? as usize),
                _ => return Err(invalid("unsupported staged protection reference")),
            };
            let update_on = stage["updateOn"].as_str().or_else(|| params["updateOn"].as_str()).unwrap_or("on_bar_close");
            if threshold < 0.0 || buffer_atr < 0.0
                || compiled.last().is_some_and(|previous| minimum_bars < previous.minimum_bars
                    || use_mfe == previous.use_mfe && threshold < previous.threshold)
                || !matches!(update_on, "on_bar_close" | "on_price_update")
                || update_on == "on_price_update" && (activation_impulse.is_some()
                    || matches!(reference, Reference::BarRetrace(..) | Reference::Structure(_)))
            {
                return Err(invalid("invalid staged protection activation or update timing"));
            }
            compiled.push(Stage {
                id: id.to_owned(), mode: mode.to_owned(), update_on: update_on.to_owned(),
                use_mfe, threshold, minimum_bars, activation_impulse, reference, buffer_atr,
            });
        }
        let retain_bars = compiled.iter().any(|stage| matches!(stage.reference, Reference::Structure(_)));
        Ok(Self { rule, stages: compiled, retain_bars })
    }

    pub(super) fn explanation(&self, state: &State, previous: Option<usize>) -> Value {
        let current = &self.stages[state.active.expect("selected protection has an active stage")];
        json!({"protectionStageId":current.id,"previousProtectionStageId":previous.map(|index|&self.stages[index].id),
            "protectionReference":current.mode,"protectionUpdateOn":current.update_on})
    }

    pub(super) fn advance(&self, lot: &mut Lot, bar: Bar, atr: Option<f64>, average_volume: Option<f64>) -> Option<f64> {
        let risk = lot.initial_risk.filter(|risk| *risk > 0.0)?;
        let atr = atr.filter(|atr| *atr > 0.0);
        let state = lot.protection.get_or_insert_with(State::default);
        if self.retain_bars && state.bars.back().is_none_or(|previous| previous.start != bar.start) {
            if state.bars.len() == 101 { state.bars.pop_front(); }
            state.bars.push_back(bar);
        }
        let direction = lot.side.direction();
        let profit = (bar.close - lot.entry_price) * direction / risk;
        let mfe = (lot.watermark - lot.entry_price) * direction;
        let reference = |stage: &Stage, bars: &VecDeque<Bar>| {
            let buffer = if stage.buffer_atr > 0.0 { stage.buffer_atr * atr? } else { 0.0 };
            let value = match &stage.reference {
                Reference::Points(distance) => lot.watermark - direction * distance,
                Reference::Percent(distance) => lot.watermark - direction * lot.watermark.abs() * distance / 100.0,
                Reference::Atr(distance) => lot.watermark - direction * atr? * distance,
                Reference::MfeRetrace(fraction) => lot.entry_price + direction * mfe * (1.0 - fraction),
                Reference::BarRetrace(fraction, impulse) => {
                    if impulse.as_ref().is_some_and(|impulse| !impulse.matches(bar, lot.side, atr, average_volume)) { return None; }
                    let span = bar.high - bar.low;
                    if lot.side == Side::Long { bar.high - span * fraction } else { bar.low + span * fraction }
                }
                Reference::Structure(width) => {
                    let extreme = |item: Bar| if lot.side == Side::Long { item.low } else { -item.high };
                    (*width..bars.len().saturating_sub(*width)).rev().find_map(|center| {
                        let value = extreme(bars[center]);
                        (center - width..=center + width).all(|index| index == center || value < extreme(bars[index]))
                            .then_some(value * direction)
                    })?
                }
            };
            Some(value - direction * buffer)
        };
        for index in state.active.map_or(0, |index| index + 1)..self.stages.len() {
            let stage = &self.stages[index];
            let metric = if stage.use_mfe { mfe / risk } else { profit };
            if metric < stage.threshold || lot.bars < stage.minimum_bars
                || stage.activation_impulse.as_ref().is_some_and(|impulse| !impulse.matches(bar, lot.side, atr, average_volume))
                || reference(stage, &state.bars).is_none()
            {
                break;
            }
            state.active = Some(index);
        }
        if let Some(candidate) = state.active.and_then(|index| reference(&self.stages[index], &state.bars)) {
            state.price = Some(state.price.map_or(candidate, |prior| {
                if lot.side == Side::Long { prior.max(candidate) } else { prior.min(candidate) }
            }));
        }
        state.price
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::EntryOrder;

    #[test]
    fn keeps_the_current_stage_until_the_impulse_reference_is_available() {
        let plan = Plan::compile("staged".into(), &json!({"stages":[
            {"stageId":"atr","activation":{"threshold":0.2},"reference":{"mode":"atr","distance":1.0},
             "updateOn":"on_price_update"},
            {"stageId":"impulse","activation":{"metric":"mfe_r","threshold":0.5,"minimumBars":2},
             "reference":{"mode":"bar_retrace","fraction":0.5,
                          "impulse":{"minRangeAtr":1.0,"minCloseLocation":0.6,"minVolumeMultiple":1.5}}}
        ]})).unwrap();
        let order = EntryOrder {
            source_time:0, source_index:0, source_occurrence:0, source_key:String::new(), id:String::new(),
            side:Side::Long, symbol:"MNQ".into(), feedback_reference:None, next_open:None, required_exit:None,
            references:Value::Null, effective_stop:None, model_limit_price:None, candidate_atr:None, route_owner:None,
            #[cfg(feature = "studio-script")]
            producer_node_id:None,
        };
        let mut lot = Lot {
            entry:0, entry_raw:100.0, entry_price:100.0, quantity:1.0, initial_quantity:1.0, side:Side::Long,
            initial_stop:Some(90.0), initial_risk:Some(10.0), initial_atr:Some(2.0), stop:Some(90.0), target:None,
            watermark:106.0, trailing_updated_stop:false, opening_range_trail_active:false,
            protection:None, triggered_partials:BTreeSet::new(),
            mae:0.0, mfe:0.0, bars:1, order, index:0, regular_hours:true, model_exit:None,
        };
        let bar = Bar { start:0, end:300, open:100.0, high:106.0, low:99.0, close:104.0,
            ny_close_second:0, volume:150.0, source_flags:0 };
        assert_eq!(plan.advance(&mut lot, bar, Some(2.0), None), Some(104.0));
        lot.watermark = 112.0;
        lot.bars = 2;
        let impulse = Bar { start:300,end:600,open:105.0,high:112.0,low:104.0,close:111.0, ..bar };
        assert_eq!(plan.advance(&mut lot, impulse, Some(2.0), None), Some(110.0));
        assert_eq!(lot.protection.as_ref().unwrap().active, Some(0));
        lot.bars = 3;
        assert_eq!(plan.advance(&mut lot, Bar { start:600,end:900,..impulse }, Some(2.0), Some(90.0)), Some(110.0));
        assert_eq!(lot.protection.as_ref().unwrap().active, Some(1));
    }
}
