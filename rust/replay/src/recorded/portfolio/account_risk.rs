use serde::{Deserialize, Serialize};
use serde_json::{Number, Value, json};

use super::super::{Bar, account::date};
use crate::{Result, invalid};

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Rules {
    #[serde(skip_serializing_if = "Option::is_none")]
    session_loss: Option<SessionLoss>,
    #[serde(skip_serializing_if = "Option::is_none")]
    equity_floor: Option<EquityFloor>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SessionLoss {
    rule_id: String,
    amount: Number,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct EquityFloor {
    rule_id: String,
    amount: Number,
    #[serde(skip_serializing_if = "Option::is_none")]
    upper_lock: Option<Number>,
}

fn amount(value: &Number) -> f64 {
    value.as_f64().expect("JSON account threshold is finite")
}

impl Rules {
    pub(in crate::recorded) fn from_effective(spec: &Value, initial_cash: f64) -> Result<Option<Self>> {
        let mut rules = Self { session_loss: None, equity_floor: None };
        let Some(items) = spec["rules"]["account"].as_array() else { return Ok(None) };
        for rule in items.iter().filter(|rule| rule["enabled"] != false) {
            let params = &rule["params"];
            let id = || rule["ruleId"].as_str().unwrap_or_default().to_owned();
            let threshold = || params["amount"].as_number().cloned().unwrap_or_else(||Number::from(0));
            let default_or = |fields: &Value, key: &str, expected: &str| fields[key].is_null() || fields[key] == expected;
            match rule["type"].as_str() {
                Some("period_loss_limit") if params["window"] == "trading_session"
                    && default_or(params, "timezone", "America/Chicago")
                    && default_or(params, "sessionReopenTime", "17:00")
                    && default_or(params, "classification", "session_lock")
                    && default_or(params, "action", "flatten_and_lock_session")
                    && (default_or(rule, "action", "block") || rule["action"] == "flatten_and_lock_session") => {
                    rules.session_loss.get_or_insert_with(|| SessionLoss { rule_id: id(), amount: threshold() });
                }
                Some("equity_floor") if default_or(params, "thresholdMode", "trailing_eod_balance")
                    && default_or(params, "operator", "lte") && default_or(params, "classification", "hard_breach")
                    && (params["upperLock"].is_null() || params["upperLock"].is_number())
                    && (default_or(rule, "action", "block") || rule["action"] == "flatten_and_halt") => {
                    rules.equity_floor.get_or_insert_with(|| EquityFloor { rule_id: id(), amount: threshold(),
                        upper_lock: params["upperLock"].as_number().cloned() });
                }
                Some("period_profit_objective" | "best_period_ratio") => {}
                _ => return Err(invalid("unsupported effective Studio account rule")),
            }
        }
        if rules.session_loss.is_none() && rules.equity_floor.is_none() {
            return Ok(None);
        }
        rules.validate(initial_cash)?;
        Ok(Some(rules))
    }

    pub(in crate::recorded) fn validate(&self, initial_cash: f64) -> Result<()> {
        if self.session_loss.is_none() && self.equity_floor.is_none()
            || self.session_loss.as_ref().is_some_and(|rule| {
                rule.rule_id.trim().is_empty() || !super::positive(amount(&rule.amount))
            })
            || self.equity_floor.as_ref().is_some_and(|rule| {
                rule.rule_id.trim().is_empty() || !super::positive(amount(&rule.amount))
                    || rule.upper_lock.as_ref().is_some_and(|upper| {
                        !super::positive(amount(upper)) || amount(upper) < initial_cash - amount(&rule.amount)
                    })
            })
        {
            return Err(invalid("invalid prepared portfolio account rules"));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(in crate::recorded) enum Action {
    LockSession,
    Halt,
}

impl Action {
    pub(in crate::recorded) fn liquidation(self) -> &'static str {
        match self {
            Self::LockSession => "flatten_and_lock_session",
            Self::Halt => "flatten_and_halt",
        }
    }

    pub(super) fn entry_block(self) -> &'static str {
        match self {
            Self::LockSession => "account_session_locked",
            Self::Halt => "account_halted",
        }
    }
}

#[derive(Clone)]
pub(in crate::recorded) struct State<'a> {
    rules: &'a Rules,
    session: Option<i64>,
    session_start_balance: f64,
    last_balance: f64,
    upper_lock: f64,
    floor: Option<f64>,
    halted: bool,
    session_locked: bool,
}

pub(in crate::recorded) struct Observation {
    pub(in crate::recorded) changed: bool,
    pub(in crate::recorded) breach: Option<(Action, f64)>,
    pub(in crate::recorded) new_hard_breach: bool,
    pub(in crate::recorded) new_session_lock: bool,
}

impl<'a> State<'a> {
    pub(in crate::recorded) fn new(rules: &'a Rules, cash: f64) -> Self {
        Self {
            rules, session: None, session_start_balance: cash, last_balance: cash,
            floor: rules.equity_floor.as_ref().map(|rule| cash - amount(&rule.amount)),
            upper_lock: rules.equity_floor.as_ref().and_then(|rule| rule.upper_lock.as_ref()).map(amount).unwrap_or(cash),
            halted: false, session_locked: false,
        }
    }

    pub(in crate::recorded) fn action(&self) -> Option<Action> {
        if self.halted {
            Some(Action::Halt)
        } else {
            self.session_locked.then_some(Action::LockSession)
        }
    }

    pub(in crate::recorded) fn rule_id(&self, action: Action) -> &'a str {
        match action {
            Action::Halt => &self.rules.equity_floor.as_ref().expect("floor breach owns a rule").rule_id,
            Action::LockSession => &self.rules.session_loss.as_ref().expect("session lock owns a rule").rule_id,
        }
    }

    pub(in crate::recorded) fn advance(&mut self, session: i64, equity: f64, balance: f64) -> Observation {
        let rolled = self.session != Some(session);
        if rolled {
            if self.session.is_some() {
                if let (Some(floor), Some(rule)) = (self.floor, self.rules.equity_floor.as_ref()) {
                    self.floor = Some(floor.max(self.last_balance - amount(&rule.amount)).min(self.upper_lock));
                }
            }
            self.session = Some(session);
            self.session_start_balance = self.last_balance;
            self.session_locked = false;
        }
        let before_halt = self.halted;
        let before_lock = self.session_locked;
        self.halted |= self.floor.is_some_and(|floor| equity <= floor);
        let session_loss = self.rules.session_loss.as_ref().map(|rule| amount(&rule.amount));
        self.session_locked |= session_loss.is_some_and(|limit| equity - self.session_start_balance <= -limit);
        self.last_balance = balance;
        let breach = if self.halted && !before_halt {
            Some((Action::Halt, self.floor.expect("floor breach has a threshold")))
        } else if self.session_locked && !before_lock && !self.halted {
            Some((Action::LockSession, self.session_start_balance - session_loss.expect("session lock has a threshold")))
        } else {
            None
        };
        Observation { changed: rolled || self.halted != before_halt || self.session_locked != before_lock, breach,
            new_hard_breach: self.halted && !before_halt, new_session_lock: self.session_locked && !before_lock }
    }

    pub(in crate::recorded) fn snapshot(&self) -> Value {
        json!({
            "sessionDate": self.session.map(date),
            "sessionStartBalance": self.session_start_balance,
            "equityFloor": self.floor,
            "hardBreach": self.halted,
            "sessionLocked": self.session_locked,
            "action": self.action().map_or("allow", Action::liquidation),
        })
    }

    pub(in crate::recorded) fn session_loss(&self) -> Option<f64> {
        self.rules.session_loss.as_ref().map(|rule| amount(&rule.amount))
    }

    pub(in crate::recorded) fn floor(&self) -> Option<f64> { self.floor }
    pub(in crate::recorded) fn session_locked(&self) -> bool { self.session_locked }
    pub(in crate::recorded) fn halted(&self) -> bool { self.halted }
    pub(in crate::recorded) fn session_start_balance(&self) -> f64 { self.session_start_balance }

    pub(super) fn evidence(&self) -> Value {
        json!({
            "configuration": self.rules,
            "sessionTimezone": "America/Chicago",
            "sessionReopenTime": "17:00",
            "state": self.snapshot(),
        })
    }
}

pub(super) fn session(bar: Bar, at_close: bool) -> i64 {
    const DAY: i64 = 86_400;
    // Chicago's 17:00 reopen is New York 18:00. A completed interval
    // ending on the boundary still belongs to the outgoing session.
    let offset = (bar.end.rem_euclid(DAY) - i64::from(bar.ny_close_second)).rem_euclid(DAY);
    let market_clock = if at_close { bar.end - 1 } else { bar.start } - offset;
    (market_clock + 6 * 3600).div_euclid(DAY)
}
