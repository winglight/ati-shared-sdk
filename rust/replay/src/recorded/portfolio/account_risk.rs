use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use super::super::{Bar, account::date};
use crate::{Result, invalid};

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Rules {
    #[serde(skip_serializing_if = "Option::is_none")]
    session_loss: Option<SessionLoss>,
    #[serde(skip_serializing_if = "Option::is_none")]
    equity_floor: Option<EquityFloor>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SessionLoss {
    rule_id: String,
    amount: f64,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct EquityFloor {
    rule_id: String,
    amount: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    upper_lock: Option<f64>,
}

impl Rules {
    pub(super) fn validate(&self, initial_cash: f64) -> Result<()> {
        if self.session_loss.is_none() && self.equity_floor.is_none()
            || self.session_loss.as_ref().is_some_and(|rule| {
                rule.rule_id.trim().is_empty() || !super::positive(rule.amount)
            })
            || self.equity_floor.as_ref().is_some_and(|rule| {
                rule.rule_id.trim().is_empty() || !super::positive(rule.amount)
                    || rule.upper_lock.is_some_and(|upper| {
                        !super::positive(upper) || upper < initial_cash - rule.amount
                    })
            })
        {
            return Err(invalid("invalid prepared portfolio account rules"));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Action {
    LockSession,
    Halt,
}

impl Action {
    pub(super) fn liquidation(self) -> &'static str {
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

pub(super) struct State<'a> {
    rules: &'a Rules,
    session: Option<i64>,
    session_start_balance: f64,
    last_balance: f64,
    upper_lock: f64,
    floor: Option<f64>,
    halted: bool,
    session_locked: bool,
}

pub(super) struct Observation {
    pub(super) changed: bool,
    pub(super) breach: Option<(Action, f64)>,
}

impl<'a> State<'a> {
    pub(super) fn new(rules: &'a Rules, cash: f64) -> Self {
        Self {
            rules, session: None, session_start_balance: cash, last_balance: cash,
            floor: rules.equity_floor.as_ref().map(|rule| cash - rule.amount),
            upper_lock: rules.equity_floor.as_ref().and_then(|rule| rule.upper_lock).unwrap_or(cash),
            halted: false, session_locked: false,
        }
    }

    pub(super) fn action(&self) -> Option<Action> {
        if self.halted {
            Some(Action::Halt)
        } else {
            self.session_locked.then_some(Action::LockSession)
        }
    }

    pub(super) fn rule_id(&self, action: Action) -> &'a str {
        match action {
            Action::Halt => &self.rules.equity_floor.as_ref().expect("floor breach owns a rule").rule_id,
            Action::LockSession => &self.rules.session_loss.as_ref().expect("session lock owns a rule").rule_id,
        }
    }

    pub(super) fn advance(&mut self, session: i64, equity: f64, balance: f64) -> Observation {
        let rolled = self.session != Some(session);
        if rolled {
            if self.session.is_some() {
                if let (Some(floor), Some(rule)) = (self.floor, self.rules.equity_floor.as_ref()) {
                    self.floor = Some(floor.max(self.last_balance - rule.amount).min(self.upper_lock));
                }
            }
            self.session = Some(session);
            self.session_start_balance = self.last_balance;
            self.session_locked = false;
        }
        let before_halt = self.halted;
        let before_lock = self.session_locked;
        self.halted |= self.floor.is_some_and(|floor| equity <= floor);
        let session_loss = self.rules.session_loss.as_ref().map(|rule| rule.amount);
        self.session_locked |= session_loss.is_some_and(|limit| equity - self.session_start_balance <= -limit);
        self.last_balance = balance;
        let breach = if self.halted && !before_halt {
            Some((Action::Halt, self.floor.expect("floor breach has a threshold")))
        } else if self.session_locked && !before_lock && !self.halted {
            Some((Action::LockSession, self.session_start_balance - session_loss.expect("session lock has a threshold")))
        } else {
            None
        };
        Observation { changed: rolled || self.halted != before_halt || self.session_locked != before_lock, breach }
    }

    pub(super) fn snapshot(&self) -> Value {
        json!({
            "sessionDate": self.session.map(date),
            "sessionStartBalance": self.session_start_balance,
            "equityFloor": self.floor,
            "hardBreach": self.halted,
            "sessionLocked": self.session_locked,
            "action": self.action().map_or("allow", Action::liquidation),
        })
    }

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
