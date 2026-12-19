//! Streaming equivalent of common.strategy_semantics.trendtracker. Signals
//! are transitions, not continuing entries. Context confirmation, risk, and
//! exit execution remain with the normal Studio lifecycle.
use super::{Atr, Bar, Clock, Rsi, decision::Signal, technical::{DirectionalMovement, HullMean}};
use crate::{Result, invalid};
use serde_json::{Value, json};
use std::collections::VecDeque;

pub(super) struct Tracker {
    hma: HullMean, rsi: Rsi, slope_atr: Atr, trade_atr: Atr,
    pub(super) dmi: DirectionalMovement,
    means: VecDeque<Option<f64>>, slopes: VecDeque<Option<f64>>,
    sorted: Vec<f64>, volumes: VecDeque<f64>,
    lookback: usize, window: usize, confirm: usize,
    up: usize, down: usize, previous: i32, trend: i32,
    midpoint: f64, min_adx: f64, normalize: bool, automatic: bool, use_adx: bool,
    pct: f64, floor: f64, cap: f64, strong: f64, hysteresis: f64,
    stop: f64, profits: [f64; 3], spike: f64,
}

impl Tracker {
    pub(super) fn compile(config: &Value, width: i64) -> Result<Self> {
        if config.as_object().is_none() || config.get("direction").is_some_and(|v|v != "long_short")
            || config.get("strategyType").is_some_and(|v|v != "mnq_trend_tracker_pro")
            || config.get("directions").is_some_and(|v|v != &json!(["BUY","SELL"]))
            || config["signalPayload"].get("quantity").is_some_and(|v|v.as_f64()!=Some(1.0))
        {
            return Err(invalid("unsupported TrendTracker configuration"));
        }
        let period = |key: &str, default:u32| -> Result<u32> {
            match config.get(key) {
                None => Ok(default),
                Some(v) => v.as_u64().filter(|n|(1..=65_536).contains(n)).map(|n|n as u32)
                    .ok_or_else(||invalid(format!("invalid TrendTracker period {key}"))),
            }
        };
        let number = |key: &str, default:f64| -> Result<f64> {
            match config.get(key) {
                None => Ok(default),
                Some(v) => v.as_f64().filter(|n|n.is_finite()).ok_or_else(||invalid(format!("invalid TrendTracker {key}"))),
            }
        };
        let flag = |key: &str| -> Result<bool> {
            config.get(key).map_or(Ok(true),|v|v.as_bool().ok_or_else(||invalid(format!("invalid TrendTracker {key}"))))
        };
        Ok(Self {
            hma: HullMean::new(period("hmaLen",55)?), rsi:Rsi::new(period("rsiLen",14)?),
            slope_atr:Atr::new(period("atrLenSlope",14)?, width),
            trade_atr:Atr::new(period("atrLenTrade",14)?, width),
            dmi:DirectionalMovement::new(period("adxLen",14)?,period("adxSmooth",14)?),
            means:VecDeque::new(), slopes:VecDeque::new(), sorted:Vec::new(), volumes:VecDeque::new(),
            lookback:period("slopeLookback",4)? as usize, window:period("autoLen",600)?.max(10) as usize,
            confirm:period("minBarsConfirm",1)? as usize, up:0, down:0, previous:0, trend:0,
            midpoint:number("rsiMid",50.)?, min_adx:number("adxThresh",15.)?,
            normalize:flag("useAtrNormSlope")?, automatic:flag("autoSlopeThresh")?, use_adx:flag("useAdxFilter")?,
            pct:number("autoPct",75.)?.clamp(0.,100.), floor:number("capFloor",6.)?, cap:number("capMult",1.8)?,
            strong:number("strongSlopePct",10.)?, hysteresis:number("trendHystPct",2.)?,
            stop:number("slMult",0.6)?, profits:[number("tp1Mult",0.8)?,number("tp2Mult",1.6)?,number("tp3Mult",2.4)?],
            spike:number("volSpikeMult",1.5)?,
        })
    }

    fn percentile(&self, pct:f64) -> f64 {
        let rank=(self.sorted.len()-1) as f64*pct/100.;
        let index=rank as usize;
        let lower=self.sorted[index];
        let upper=self.sorted[(index+1).min(self.sorted.len()-1)];
        lower+(upper-lower)*(rank-index as f64)
    }

    pub(super) fn update<'a>(&mut self, bar:Bar, clock:&'a Clock<'_>, index:usize) -> Option<Signal<'a>> {
        let close=bar.close;
        let mean=self.hma.update(Some(close));
        let rsi=self.rsi.update(close);
        let atr_s=self.slope_atr.update(bar.start,bar.high,bar.low,close);
        let atr=self.trade_atr.update(bar.start,bar.high,bar.low,close);
        let adx=self.dmi.update(bar)[2];
        self.volumes.push_back(bar.volume);
        if self.volumes.len()>20 {self.volumes.pop_front();}
        let prior=self.means.back().copied().flatten();
        self.means.push_back(mean);
        let old=if self.means.len()>self.lookback {self.means.pop_front().flatten()} else {None};
        let slope=mean.zip(old).and_then(|(m,o)| {
            if let Some(a)=atr_s.filter(|a|self.normalize && *a!=0.) {Some((m-o)/a*100.)}
            else {prior.filter(|p|*p!=0.).map(|p|(m-p)/p*100.)}
        });
        if self.slopes.len()==self.window && let Some(Some(out))=self.slopes.pop_front() {
            let i=self.sorted.binary_search_by(|n|n.total_cmp(&out)).expect("retained absolute slope");
            self.sorted.remove(i);
        }
        self.slopes.push_back(slope.map(f64::abs));
        if let Some(value)=slope.map(f64::abs) {
            self.sorted.insert(self.sorted.partition_point(|x|*x<value),value);
        }
        if index<79 {return None;}
        let (mean, rsi, _)=(mean?,rsi?,old?);
        let slope=slope.unwrap_or(0.);
        let threshold=if self.automatic && self.sorted.len()==self.window {
            self.percentile(self.pct).min(self.floor.max(self.percentile(50.)*self.cap))
        } else {self.floor};
        let high_adx=adx.is_some_and(|a|a>=self.min_adx);
        let ok=!self.use_adx || high_adx;
        self.up=if ok && slope>threshold && close>=mean && rsi>=self.midpoint {self.up+1} else {0};
        self.down=if ok && slope< -threshold && close<=mean && rsi<=self.midpoint {self.down+1} else {0};
        let sign=if self.up>=self.confirm {1} else if self.down>=self.confirm {-1} else {0};
        if sign!=0 && (self.trend==0 || self.trend*sign<0 && slope*f64::from(sign)>self.hysteresis) {
            self.trend=sign*if slope.abs()>=self.strong && high_adx {2} else {1};
        }
        if std::mem::replace(&mut self.previous,sign)==sign || sign==0 {return None;}
        let distance=atr.filter(|n|*n!=0.).map(|n|n*f64::from(sign));
        let targets=distance.map(|d|self.profits.map(|p|close+d*p).to_vec()).unwrap_or_default();
        let volume=self.volumes.iter().sum::<f64>()/20.;
        let fields=json!({
            "trend":self.trend, "rsi":rsi, "adx":adx, "atr":atr, "hma":mean,
            "hmaSlopePct":slope, "slopeThreshold":threshold,
            "stopLoss":distance.map(|d|close-d*self.stop), "takeProfits":targets,
            "volumeSpike":volume!=0. && bar.volume>=volume*self.spike,
        });
        Some(Signal::tracker(clock, index, close, if sign>0 {"BUY"} else {"SELL"}, fields))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::compile;

    #[test]
    fn named_guard_inputs_and_research_output() {
        let source=|id:&str, tf:&str|json!({"nodeId":id,"enabled":true,"type":"source.market_bars",
            "config":{"symbol":"MNQ","timeframe":tf,"instrument":"futures","dataMode":"historical"}});
        let bars=|id:&str, dest:&str|json!({"fromNodeId":id,"toNodeId":dest,"fromPath":"$.data.bars","toInputKey":"bars"});
        let decision=|id:&str,dest:&str|json!({"fromNodeId":id,"toNodeId":dest,"fromPath":"$","toInputKey":"decision"});
        let pack=|id:&str|json!({"nodeId":id,"enabled":true,"type":"feature.indicator_pack","config":{"hmaLen":55}});
        let features=|id:&str|json!({"fromNodeId":id,"toNodeId":"guard","fromPath":"$","toInputKey":"features",
            "toInputAlias":id,"toInputHandle":"features"});
        let mut workflow=json!({
            "outputNodeId":"output","workflowConfig":{"liveTradingEnabled":false},
            "executionProfile":{"timezone":"America/New_York","mode":"research"},
            "nodes":[source("p","5m"),source("h","1h"),source("d","1d"),pack("a"),pack("b"),
                {"nodeId":"tracker","type":"strategy.trend_tracker","enabled":true,"config":{}},
                {"nodeId":"guard","type":"risk.trend_guardrails","enabled":true,"config":{}},
                {"nodeId":"output","type":"execution.trade_signal_batch","enabled":true,"config":{"mode":"research","publish":true}}],
            "edges":[bars("p","tracker"),bars("h","a"),bars("d","b"),decision("tracker","guard"),
                decision("guard","output"),features("a"),features("b")]});
        assert_eq!(compile(&workflow).unwrap().context_sources().len(),2);
        workflow["edges"][5]["toInputHandle"]=json!("unverified");
        assert!(compile(&workflow).is_err());
        workflow["edges"][5]["toInputHandle"]=json!("features");
        workflow["workflowConfig"]["liveTradingEnabled"]=json!(true);
        assert!(compile(&workflow).is_err());
    }

    #[test]
    fn transitions_match_shared_python_strategy() {
        let mut tracker=Tracker::compile(&json!({"slopeLookback":2,"trendHystPct":1}),300).unwrap();
        let bars: Vec<_>=(0_i64..1200).map(|i| {
            let start=1_600_000_200+i*300+if i>500 {3600} else {0};
            let close=10_000.+(i%80-40).abs() as f64*1.25+(i*7%13) as f64*0.25;
            Bar {start,end:start+300,open:close,close,high:close+2.,low:close-2.,
                ny_close_second:0,volume:(100+i%11) as f64,source_flags:0}
        }).collect();
        tracker.dmi.initialize(&bars);
        let mut signals=Vec::new();
        for (i,bar) in bars.into_iter().enumerate(){
            let clock=Clock::new(bar,"MNQ","5m").unwrap();
            if let Some(signal)=tracker.update(bar,&clock,i) { signals.push(json!(signal)); }
        }
        // Golden transitions from emit_trendtracker_state_machine_signals
        // for the synthetic series above, including the gap and rolling threshold.
        let indices:Vec<_>=signals.iter().map(|s|s["barIndex"].as_u64().unwrap()).collect();
        assert_eq!(indices,[79,90,129,169,209,249,289,329,369,409,449,489,529,569,609,649,663,701,742,
            782,822,862,901,942,981,1022,1062,1102,1142,1181]);
        assert_eq!(signals[16]["action"],"SELL");
        let last=signals.last().unwrap();
        assert_eq!(last["action"],"BUY");
        assert_eq!(last["confidence"],0.79);
        for (key,expected) in [("adx",35.97515336357133),("rsi",76.15476726851199),
            ("atr",4.477198009398772),("hma",10014.694294129324),("slopeThreshold",82.44669083050775),
            ("stopLoss",10026.56368119436)] {
            assert!((last[key].as_f64().unwrap()-expected).abs()<1e-8);
        }
    }
}
