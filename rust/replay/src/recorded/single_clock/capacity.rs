use std::collections::BTreeSet;

use super::*;

#[derive(Clone, serde::Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct CapacitySpec {
    schema_version: String,
    max_concurrent_entries: usize,
    per_entry_quantity: u8,
    direction_policy: String,
    opposite_signal_policy: String,
    #[serde(skip)]
    hash: String,
}

impl CapacitySpec {
    pub(in crate::recorded) fn compile(value: &Value, quantity: f64) -> Result<Option<Self>> {
        if value.is_null() { return Ok(None); }
        let mut spec: Self = serde_json::from_value(value.clone())?;
        if spec.schema_version != "historical-entry-capacity.v1" || spec.per_entry_quantity != 1
            || quantity != 1.0 || !matches!(spec.max_concurrent_entries, 1 | 2 | 5)
            || spec.direction_policy != "single_direction" || spec.opposite_signal_policy != "close_only_when_enabled" {
            return Err(invalid("invalid frozen entry capacity contract"));
        }
        spec.hash = format!("{:x}",Sha256::digest(value.to_string()));
        Ok(Some(spec))
    }
}

#[derive(Default)]
struct Slot {
    lot: Option<Lot>,
    pending: Option<EntryOrder>,
    exit: Option<PendingExit>,
}

pub(super) struct CapacityBook {
    spec: CapacitySpec,
    slots: Vec<Slot>,
    observed_fills: BTreeSet<String>,
}

impl CapacityBook {
    pub(super) fn new(spec: CapacitySpec) -> Self {
        Self { slots: Vec::with_capacity(spec.max_concurrent_entries), spec, observed_fills: BTreeSet::new() }
    }

    pub(super) fn open_entries(&self) -> Vec<OpenEntry> {
        self.slots.iter().filter_map(|slot| slot.lot.as_ref()).map(Lot::open_entry).collect()
    }

    #[cfg(feature = "studio-script")]
    pub(super) fn script_positions(&self) -> Vec<Value> {
        self.slots.iter().filter_map(|slot| slot.lot.as_ref()).map(|lot| lot.script_position(true)).collect()
    }

    fn observation(&self) -> Value {
        let open: Vec<_> = self.slots.iter().filter_map(|slot|slot.lot.as_ref()).map(|lot|lot.order.source_key.as_str()).collect();
        let pending: Vec<_> = self.slots.iter().filter_map(|slot|slot.pending.as_ref()).collect();
        let direction = self.slots.first().and_then(|slot|slot.lot.as_ref().map(|lot|lot.side)
            .or_else(||slot.pending.as_ref().map(|pending|pending.side)));
        json!({"contractHash":self.spec.hash,"maxConcurrentEntries":self.spec.max_concurrent_entries,
            "occupiedEntries":self.slots.len(),"direction":direction.map(|side|side.position().to_ascii_lowercase()),
            "openSourceSignalKeys":open,"pendingOrderIds":pending.iter().map(|order|&order.id).collect::<Vec<_>>(),
            "pendingSourceSignalKeys":pending.iter().map(|order|&order.source_key).collect::<Vec<_>>()})
    }

    fn decision(&self, side: Side) -> Option<&'static str> {
        let held = self.slots.first().and_then(|slot|slot.lot.as_ref().map(|lot|lot.side)
            .or_else(||slot.pending.as_ref().map(|pending|pending.side)));
        if held.is_some_and(|prior|prior != side) { return Some("DIRECTION_CONFLICT"); }
        if self.slots.len() >= self.spec.max_concurrent_entries { return Some("CAPACITY_FULL"); }
        None
    }
}

impl Ledger<'_> {
    fn load_slot(&mut self, slot: Slot) {
        self.lot = slot.lot;
        self.pending_entry = slot.pending;
        self.pending_exit = slot.exit;
    }

    fn pack_slot(&mut self) -> Slot {
        Slot { lot:self.lot.take(), pending:self.pending_entry.take(), exit:self.pending_exit.take() }
    }

    fn protection(&self, bar: Bar) -> Option<Protection> {
        self.lot.as_ref().and_then(|lot| {
            lot.stop.and_then(|stop| protective_fill(bar, lot.side, stop, self.terms.tick_size, false))
                .or_else(|| lot.target.and_then(|target| protective_fill(bar, lot.side, target, self.terms.tick_size, true)))
        })
    }

    fn other_exposure<'b>(&mut self, slots: impl Iterator<Item = &'b Slot>) {
        self.existing_quantity = 0.0;
        self.existing_cost = 0.0;
        self.reservations = 0;
        for slot in slots {
            if let Some(lot) = &slot.lot {
                let units = lot.quantity*lot.side.direction();
                self.existing_quantity += units;
                self.existing_cost += units*lot.entry_price;
            }
            self.reservations += usize::from(slot.pending.is_some());
        }
    }

    pub(super) fn open_capacity_orders(&mut self, book: &mut CapacityBook, result: &mut Events,
                                       bar: Bar, previous_atr: Option<f64>) -> Result<bool> {
        let mut filled = false;
        for index in 0..book.slots.len() {
            let slot = std::mem::take(&mut book.slots[index]);
            self.other_exposure(book.slots.iter());
            self.load_slot(slot);
            filled |= self.advance_open_orders(result,bar,previous_atr)?;
            book.slots[index] = self.pack_slot();
        }
        book.slots.retain(|slot|slot.lot.is_some() || slot.pending.is_some());
        Ok(filled)
    }

    fn observe_capacity_account(&mut self, book: &mut CapacityBook, result: &mut Events, bar: Bar, intrabar: bool,
                                observed_sources: Option<(Vec<usize>,Value)>, opened: Option<i64>) -> Result<()> {
        if self.account.is_none() && self.account_limits.is_none() { return Ok(()); }
        let clock = opened.map_or_else(|| Clock::new(bar), |time| Clock::daily(bar, time, time));
        let mut equity = self.cash;
        let mut positions = Vec::new();
        let mut protection: Option<(usize,Protection,Side)> = None;
        for (index,slot) in book.slots.iter().enumerate() {
            let Some(lot) = &slot.lot else { continue; };
            let mut price = if lot.entry >= bar.end {bar.close} else {lot.adverse_price(bar)};
            if intrabar && let Some(fill) = lot.stop.and_then(|stop|protective_fill(bar,lot.side,stop,self.terms.tick_size,false)) {
                price = fill.raw_price;
                if protection.as_ref().is_none_or(|(_,prior,side)|(price-prior.raw_price)*side.direction()>0.0) {
                    protection = Some((index,fill,lot.side));
                }
            }
            equity = lot.mark(equity,price,self.terms.point_value);
            positions.push(lot.observation(self.terms.point_value));
        }
        if let Some(mut preview) = self.account_limits.clone() && let Some((index, stop, side)) = protection {
            preview.advance(clock.day,equity,self.cash);
            if let Some(action) = preview.action() && let Some(limit) = self.capacity_liquidation(&preview,action,&positions,bar)? {
                if (stop.raw_price - limit.raw_price)*side.direction() > 0.0 {
                    let raw = stop.raw_price;
                    let at_stop = Bar {open:raw,high:raw,low:raw,close:raw,..bar};
                    self.observe_capacity_account(book,result,at_stop,false,observed_sources,opened)?;
                    if let Some(slot) = book.slots.get_mut(index) {
                        self.load_slot(std::mem::take(slot));
                        self.settle(result,bar,bar.end,raw,stop.reason,Some(stop.reason),Some(&stop))?;
                        self.pending_exit = None;
                        *slot = self.pack_slot();
                        book.slots.retain(|slot|slot.lot.is_some() || slot.pending.is_some());
                    }
                    return self.observe_capacity_account(book,result,bar,true,None,opened);
                }
            }
        }
        let observation = self.account_limits.as_mut().map(|state|state.advance(clock.day,equity,self.cash));
        let state = self.account_limits.as_ref();
        if let Some(account) = &mut self.account {
            let post_fill: Vec<_> = positions.iter().filter_map(|position| {
                book.observed_fills.insert(position.source_key.to_owned()).then_some(position.source_key)
            }).collect();
            account.observe_positions(&clock,&positions,&post_fill,self.cash,equity,observed_sources.is_some(),state.zip(observation.as_ref()))?;
            if let Some((sources,observation)) = observed_sources {
                account.event(Step::CapacitySources {time:bar.start,sources,observation});
            }
        }
        let Some((state, action)) = state.and_then(|state|state.action().map(|action|(state,action))) else { return Ok(()); };
        if observation.is_some_and(|observation|observation.new_hard_breach || observation.new_session_lock) {
            self.latest_account_trigger = Some(json!({"type":"account_risk","ruleId":state.rule_id(action),
                "timestamp":utc_clock(bar.start),"sessionDate":super::super::super::account::date(clock.day),
                "balance":self.cash,"equity":equity,"equityFloor":state.floor(),"hardBreach":state.halted(),
                "sessionLocked":state.session_locked(),"action":action.liquidation(),
                "reason":if intrabar {"intrabar account limit"} else {"account limit"}}));
        }
        let fill = self.capacity_liquidation(state,action,&positions,bar)?;
        let rule = match action {
            account_risk::Action::Halt => "account.maximum_loss_limit",
            account_risk::Action::LockSession => "optional.daily_loss_limit",
        };
        self.cancel_capacity_orders(book,result,bar.start,action.liquidation());
        for slot in book.slots.drain(..).filter(|slot|slot.lot.is_some()) {
            self.load_slot(slot);
            let raw = fill.as_ref().map_or(bar.close, |fill|fill.raw_price);
            self.settle(result,bar,bar.end,raw,action.liquidation(),Some(rule),fill.as_ref())?;
            if let Some(trigger) = &self.latest_account_trigger {
                result.trades.last_mut().expect("account liquidation settled a lot")["riskTrigger"] = trigger.clone();
            }
            self.pending_exit = None;
        }
        Ok(())
    }

    fn capacity_liquidation(&self, state: &account_risk::State<'_>, action: account_risk::Action,
                            positions: &[PositionObservation<'_>], bar: Bar) -> Result<Option<Protection>> {
        let Some(first) = positions.first() else { return Ok(None); };
        let side = first.side;
        let quantity: f64 = positions.iter().map(|lot|lot.quantity).sum();
        let price = positions.iter().map(|lot|lot.entry_price*lot.quantity).sum::<f64>()/quantity;
        let threshold = match action {
            account_risk::Action::Halt => state.floor().expect("account equity floor"),
            account_risk::Action::LockSession => state.session_start_balance() - state.session_loss().expect("account loss limit"),
        };
        let level = price + (threshold-self.cash)/(quantity*self.terms.point_value*side.direction());
        protective_fill(bar,side,level,self.terms.tick_size,false).map(Some)
            .ok_or_else(||invalid("Account liquidation threshold has no reachable executable tick in the observed bar"))
    }

    fn cancel_capacity_orders(&mut self, book: &mut CapacityBook, result: &mut Events, time: i64, reason: &'static str) {
        for slot in &mut book.slots {
            if let Some(order) = slot.pending.take() {
                result.events.push(json!(["ORDER_TERMINAL",time,"CANCELLED",false,reason,order.id,order.source_key]));
                if let Some(account) = &mut self.account {
                    account.event(Step::CapacityCancelled {time,source_key:order.source_key,reason});
                }
            }
        }
    }

    pub(super) fn close_capacity_orders(&mut self, book: &mut CapacityBook, result: &mut Events, bar: Bar,
                                        sources: Vec<SourceSignal<'_>>, last: bool,
                                        daily: Option<(i64, super::super::daily_clock::Row)>) -> Result<()> {
        let at_close = matches!(self.terms.fill,FillModel::BarClose);
        let mut entries = Vec::new();
        let mut blocked = Vec::new();
        let mut source_occurrences = Vec::new();
        for (occurrence, (source,side)) in sources.iter().filter_map(|source|
            source.entry_side().map(|side|(source,side))).enumerate() {
            if self.account.is_some() {
                source_occurrences.push(occurrence);
                result.sources.push((occurrence,Source {key:source.key.clone(),signal:source.row.clone(),
                    index:self.scored_bars,order_id:String::new(),risk_decisions:Vec::new()}));
            }
            if let Some(reason) = book.decision(side) {
                blocked.push((occurrence,reason));
                result.events.push(json!(["EXECUTION_GATE",bar.start,reason,book.slots.len(),source.key]));
            } else {
                entries.push((occurrence,source.clone(),side));
            }
        }
        let observation = (!source_occurrences.is_empty()).then(||(source_occurrences,book.observation()));
        let opened = daily.map(|(_, clock)| clock.open);
        self.observe_capacity_account(book,result,bar,true,observation,opened)?;
        if let Some(account) = &mut self.account {
            for (occurrence,reason) in blocked {
                account.event(Step::PolicyBlocked {time:bar.start,occurrence,reason});
            }
        }
        for slot in &mut book.slots {
            self.load_slot(std::mem::take(slot));
            let protection = self.protection(bar);
            self.advance_position_at_close(result,bar,&sources,protection,at_close,daily)?;
            *slot = self.pack_slot();
        }
        book.slots.retain(|slot|slot.lot.is_some() || slot.pending.is_some());
        for (occurrence, source, side) in entries {
            if let Some(reason) = book.decision(side) {
                if let Some(account) = &mut self.account {
                    account.event(Step::CapacityRegate {time:bar.start,occurrence,reason,observation:book.observation()});
                }
                continue;
            }
            self.other_exposure(book.slots.iter());
            self.advance_entry_candidate(result,bar,source,side,occurrence,at_close,true,false)?;
            let slot = self.pack_slot();
            if slot.lot.is_some() || slot.pending.is_some() { book.slots.push(slot); }
        }
        self.observe_capacity_account(book,result,bar,false,None,opened)?;
        let mut terminal_start=None;
        if last || self.flatten_at_end && self.research_close == Some(bar.end) {
            if book.slots.iter().any(|slot|slot.exit.as_ref().and_then(|exit|exit.next_open).is_some_and(|clock|clock.exact)) {
                return Err(invalid("exact_next_bar_open_exit_unavailable"));
            }
            for lot in book.slots.iter().filter_map(|slot| slot.lot.as_ref()) {
                if let Some(policy) = self.session_policy {
                    policy.assert_complete(lot.entry,self.requested_end.unwrap_or(bar.end))?;
                }
            }
            let flattening = self.flatten_at_end && book.slots.iter().any(|slot|slot.lot.is_some());
            let (cancel_at, cancel_reason) = if flattening { (bar.start, "flatten_at_end") } else { (bar.end, "end_of_window") };
            self.cancel_capacity_orders(book,result,cancel_at,cancel_reason);
            if self.flatten_at_end {
                terminal_start = Some(result.trades.len());
                for slot in book.slots.drain(..) {
                    self.load_slot(slot);
                    if self.lot.is_some() {
                        self.settle(result,bar,bar.end,bar.close,"flatten_at_end",None,None)?;
                    }
                    self.pending_exit = None;
                }
            }
        }
        let equity = book.slots.iter().filter_map(|slot|slot.lot.as_ref())
            .fold(self.cash, |equity,lot|lot.mark(equity,bar.close,self.terms.point_value));
        if self.research_equity {
            result.research_observation = Some(super::super::research_session::Observation {
                equity,cash:self.cash,terminal_start,exposed:book.slots.iter().any(|slot|slot.lot.is_some()),
            });
        }
        self.observe_equity(bar, daily.map(|(_, clock)| clock), equity);
        self.scored_bars += 1;
        if last {
            result.days = Some(self.observed_days()?);
            result.observations = self.account.take().map(|account|account.finish_portfolio(self.scored_bars)).transpose()?;
        }
        Ok(())
    }
}
