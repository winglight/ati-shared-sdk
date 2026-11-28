"""Project native BBE75 results into the frozen Studio report contracts."""

from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace
import subprocess
from time import perf_counter

from pydantic_core import from_json

from ati_shared_sdk.common.historical_runtime.data_day_equity import ObservedDataDayEquity
from ati_shared_sdk.common.historical_runtime.event_trace import trace_scope, trace_source_key
from ati_shared_sdk.common.historical_runtime.prices import HISTORICAL_EXECUTION_PRICE_VERSION
from ati_shared_sdk.common.order_lifecycle import _stable_order_id, _timestamp
from strategy_studio_service.backtest_runner import _RunState
from strategy_studio_service.backtest_schemas import StudioBacktestRunSummary, StudioBacktestTradeRecord
from strategy_studio_service.historical_simulation import HistoricalSimulationAdapter
from strategy_studio_service.simulation_runner import _ExperimentResult, _ReplayData


def stamp(epoch):
    return datetime.fromtimestamp(epoch, UTC)


def raw_signal(row):
    rule = f"main:{row['side']}"
    return {
        "timestamp": stamp(row["time"]), "barIndex": 1, "symbol": "MNQ", "timeframe": "1m",
        "action": "BUY" if row["side"] == "long" else "SELL", "side": row["side"],
        "price": row["price"], "entryPrice": row["price"], "confidence": 1,
        "reason": rule, "matchedRuleIds": [rule], "replaySource": "signal_rule_engine_dsl_v3",
        "referenceLevels": {"structureExtreme": row["structureExtreme"]},
    }


class Receipt:
    def __init__(self, directory):
        self.economics = directory / "economics.jsonl"
        raw = from_json((directory / "report-facts.json").read_bytes())
        if raw["schema"] != "ati-bbe75-studio-facts.v1":
            raise ValueError("unexpected Rust report receipt")
        self.execution = raw["execution"]
        self.account = raw["account"]
        self.bars = self.execution["bars"]
        self.last_time = self.execution["lastBar"]
        with (directory / "decisions.jsonl").open("rb") as stream:
            rows = [from_json(line) for line in stream]
        self.signals = {row["time"]: raw_signal(row) for row in rows}
        self.indices = {int(key): value for key, value in self.execution["signals"].items()}
        self.fills = {row["time"]: row for row in self.execution["entries"]}
        self.exits = {row["time"]: row for row in self.execution["exits"]}
        if self.signals.keys() != self.indices.keys() or len(self.signals) != len(rows) or self.bars == 0:
            raise ValueError("incomplete Rust report clock")

    @classmethod
    def execute(cls, rust, fixture, output, smoke):
        directory = output / "rust-features"
        started = perf_counter()
        subprocess.run([str(rust), "bbe75-features", str(fixture), str(directory),
                        "smoke" if smoke else "long"], check=True)
        executed = perf_counter()
        receipt = cls(directory)
        receipt.timing = {"nativeExecution": executed - started, "receiptDecode": perf_counter() - executed}
        return receipt

    def binds(self, trace, audit=None):
        self.orders = {}
        self.sources = {}
        self.trade_rows = {}
        self.positions = {}
        with trace_scope(trace):
            for epoch, raw in self.signals.items():
                index = self.indices[epoch]
                if audit is None:
                    candidate = raw
                    key = trace_source_key(candidate)
                else:
                    bar = {"timestamp": raw["timestamp"], "end": stamp(epoch + 60)}
                    candidate = audit.source_batch(raw, bar, index)["_backtestCandidates"][0]
                    key = candidate["sourceSignalKey"]
                self.sources[epoch] = (key, candidate)
            for fill in self.fills.values():
                time, source = fill["time"], fill["source"]
                key, signal = self.sources[source]
                order_id = _stable_order_id("entry", signal, self.indices[source], _timestamp(signal["timestamp"]))
                self.orders[source] = order_id
                self.positions[time] = SimpleNamespace(
                    source=source, side=fill["side"].upper(), symbol="MNQ", quantity=1.0,
                    entry_time=stamp(time), entry_price=fill["price"],
                    entry_order={"quantity": 1.0, "filledEntryQuantity": 1.0,
                                 "timestamp": signal["timestamp"].isoformat(), "sourceSignalKey": key,
                                 "nativeOrderId": order_id},
                )
        for number, (time, exit) in enumerate(self.exits.items(), 1):
            fill = self.fills[exit["entryTime"]]
            position = self.positions[fill["time"]]
            risk_points = abs(fill["price"] - fill["initialStop"])
            rule = exit["reason"] if exit["protection"] is not None else None
            slippage = {"model": "fixed_ticks", "ticksPerFill": 1.0, "tickSize": .25,
                        "entryRawPrice": fill["rawPrice"], "entryPriceImpact": abs(fill["price"] - fill["rawPrice"]),
                        "exitRawPrice": exit["rawPrice"], "exitPriceImpact": abs(exit["price"] - exit["rawPrice"]),
                        "executionPriceVersion": HISTORICAL_EXECUTION_PRICE_VERSION}
            if rule:
                protection = exit["protection"]
                slippage.update(theoreticalTriggerPrice=protection["theoreticalPrice"],
                                executableOrderPrice=protection["orderPrice"],
                                orderType="STP" if rule == "stop_loss" else "LMT", priceIncrement=.25)
            trade = StudioBacktestTradeRecord(
                tradeId=f"trade_{number:04d}", symbol="MNQ", side=position.side, quantity=1.0, pointValue=2.0,
                entryTime=position.entry_time, entryPrice=fill["price"], exitTime=stamp(time), exitPrice=exit["price"],
                pnl=exit["net"], exitReason=exit["reason"], holdingSeconds=time - fill["time"],
                mae=exit["mae"], mfe=exit["mfe"], eeRuleId=rule, grossPnl=exit["gross"], commission=exit["fee"],
                initialStopRisk={"schemaVersion": "initial-stop-risk.v1", "basis": "CLOSED_LOT_QUANTITY",
                                 "state": "OBSERVED", "initialStopPrice": fill["initialStop"],
                                 "initialRiskPoints": risk_points, "initialRiskAmount": risk_points * 2.0},
                slippageEvidence=slippage, orderRunnerPlan=None,
            )
            if audit is not None:
                trade.__pydantic_extra__.update(holdingBars=exit["holdingBars"], entryOrder=position.entry_order)
            self.trade_rows[time] = trade

    def data_days(self, request):
        recorder = ObservedDataDayEquity.for_request(request)
        recorder.observations = {
            day: {"date": day, "observedBarCount": count, "equity": equity}
            for key, (count, equity) in self.execution["days"].items()
            for day in (stamp(int(key) * 86400).date().isoformat(),)
        }
        if sum(item["observedBarCount"] for item in recorder.observations.values()) != self.bars:
            raise ValueError("native data-day observations do not cover the scored bars")
        return recorder

    def emit_trace(self, trace, signals, dump):
        counts = Counter()
        active = None
        seen_bars = 0
        with self.economics.open("rb") as stream:
            for line in stream:
                if line.startswith(b'["BAR",') and trace.stream is None:
                    seen_bars += 1
                    continue
                kind, epoch, *row = from_json(line)
                at = stamp(epoch)
                if kind == "BAR":
                    seen_bars += 1
                    cash, equity, held, pending = row
                    if held is not None:
                        held[3] = stamp(held[3])
                    dump(trace.stream, {"kind": kind, "state": [at, cash, equity, held, pending, dict(counts)]})
                    continue
                if kind == "FILL":
                    active = self.positions[epoch]
                    counts[at.date().isoformat()] += 1
                    key = active.entry_order["sourceSignalKey"]
                    order_id = active.entry_order["nativeOrderId"]
                    facts = {"orderId": order_id, "quantity": 1.0, "price": active.entry_price}
                elif kind == "ORDER_TERMINAL":
                    key = active.entry_order["sourceSignalKey"]
                    facts = {"orderId": active.entry_order["nativeOrderId"], "lifecycleState": row[0],
                             "appliedEntry": row[1], "reason": "entry_price_touched"}
                elif kind == "SIGNAL":
                    key, _ = self.sources[epoch]
                    trace.decision_time = stamp(epoch + 60)
                    signal_source = epoch
                    facts = {"barIndex": self.indices[epoch], "action": row[0], "symbol": "MNQ"}
                    if signals is not None:
                        dump(signals, self.signals[epoch])
                elif kind == "OPPORTUNITY":
                    key, _ = self.sources[signal_source]
                    facts = dict(zip(("positionOpen", "pendingEntry", "pendingExit", "accountAllowed"), row, strict=True))
                elif kind == "RISK":
                    key, _ = self.sources[epoch]
                    facts = {"allowed": row[0]}
                elif kind == "ORDER":
                    key, _ = self.sources[epoch]
                    facts = {"orderId": self.orders[epoch], "state": row[0], "quantity": float(row[1])}
                elif kind == "EE_DECISION":
                    key = active.entry_order["sourceSignalKey"]
                    facts = {"action": row[0], "ruleId": None}
                elif kind in {"EE", "EXIT"}:
                    trade = self.trade_rows[epoch]
                    exit = self.exits[epoch]
                    key = active.entry_order["sourceSignalKey"]
                    facts = {"orderId": active.entry_order["nativeOrderId"], "tradeId": trade.trade_id,
                             "ruleId": trade.ee_rule_id, "reason": trade.exit_reason, "quantity": trade.quantity,
                             "price": exit["price"], "grossPnl": exit["gross"],
                             "commission": exit["fee"], "netPnl": exit["net"]}
                    active = None
                else:
                    raise ValueError(f"unrecognized native event: {kind}")
                trace.emit(kind, timestamp=at, source_key=key, **facts)
        if self.bars != seen_bars or active is not None:
            raise ValueError("incomplete native economics trace")
        trace.observed_bars = seen_bars
        trace.final = True


def project_backtest(receipt, trace, signals, dump, runner, workflow, request, fields):
    receipt.binds(trace)
    receipt.emit_trace(trace, signals, dump)
    summary = StudioBacktestRunSummary(**fields)
    state = _RunState(request=request, summary=summary)
    runner._runs[fields["runId"]] = state
    state.execution_trace = trace
    state.summary.total_bars = state.summary.processed_bars = receipt.bars
    state.emitted_signal_count = len(receipt.signals)
    state.emitted_signal_types["entryCount"] = len(receipt.signals)
    if receipt.signals:
        state.first_signal_time = stamp(next(iter(receipt.signals))).isoformat()
        state.last_signal_time = stamp(next(reversed(receipt.signals))).isoformat()
    state.trades.extend(receipt.trade_rows.values())
    for trade in state.trades:
        long = trade.side == "LONG"
        state.markers.extend((
            {"time": trade.entry_time.isoformat(), "position": "belowBar" if long else "aboveBar",
             "color": "#16a34a" if long else "#dc2626", "shape": "arrowUp" if long else "arrowDown",
             "text": f"{trade.side} entry", "price": trade.entry_price},
            {"time": trade.exit_time.isoformat(), "position": "aboveBar" if long else "belowBar",
             "color": "#2563eb", "shape": "arrowDown" if long else "arrowUp",
             "text": f"exit {trade.pnl:.2f}", "price": trade.exit_price, "tradeId": trade.trade_id},
        ))
    state.data_day_equity = receipt.data_days(request)
    state.max_drawdown = receipt.execution["maxDrawdown"]
    state.max_drawdown_pct = receipt.execution["maxDrawdownPct"]
    for epoch, equity, drawdown in receipt.execution["extrema"]:
        clock = stamp(epoch).isoformat()
        state.equity_curve.append({"time": clock, "value": equity})
        state.drawdown_curve.append({"time": clock, "value": drawdown})
    started = perf_counter()
    report = runner._build_report(fields["runId"], workflow).model_dump(mode="json", by_alias=True)
    receipt.timing["studioReportBuilder"] = perf_counter() - started
    return report, [row.model_dump(mode="json", by_alias=True) for row in state.trades]


async def project_simulation(receipt, trace, signals, dump, owner, workflow, request, fields):
    async def ignore_progress(**_kwargs):
        pass

    run_id = fields["runId"]
    adapter = HistoricalSimulationAdapter(owner, run_id=run_id, request=request, workflow=workflow,
                                          experiment_id="baseline", progress=ignore_progress)
    risk = adapter._effective_risk_spec(workflow, adapter.state.request)
    if any(risk["rules"].values()):
        raise ValueError("the recorded Rust account receipt requires an empty risk rule set")
    audit = adapter._historical_observer
    recorder = audit.account_recorder
    receipt.binds(trace, audit=audit)
    receipt.emit_trace(trace, signals, dump)
    trades = {}
    for epoch, row in receipt.trade_rows.items():
        trade = row.model_dump(mode="json", by_alias=True)
        trade.update(experimentId="baseline", maePoints=-abs(trade["mae"]), mfePoints=trade["mfe"])
        trades[epoch] = trade

    for before, step in receipt.account["steps"]:
        if before < recorder._sequence:
            raise ValueError("out-of-order native account sequence")
        recorder._sequence = before
        kind = step["kind"]
        if kind == "advance":
            row = step["row"]
            if row["sequence"] != before + 1:
                raise ValueError("incomplete native account observation")
            recorder._sequence = row["sequence"]
            recorder.latest = recorder.bar_observation = row
            if row["phase"] == "post_fill_account_observation":
                recorder.sources[row["sourceSignalKey"]]["firstPostFillSequence"] = row["sequence"]
            recorder._retain(row)
            continue
        time = step["time"]
        if kind == "admission":
            key, signal = receipt.sources[time]
            audit.risk(signal, allowed=True)
            recorder.risk_check_clock(signal, timestamp=signal["timestamp"], trading_timezone="UTC")
            recorder.admission(signal, allowed=True, event_time=stamp(time + 60))
            await adapter._admit_historical_entry(signal, {}, SimpleNamespace(account_rule_state=None))
            audit.pending_sequences[key] = recorder.pending(key, state="SUBMITTED", pending_kind="entry",
                                                            event_time=str(signal["timestamp"]), quantity=1.0)
        elif kind == "blocked":
            key, _ = receipt.sources[time]
            recorder.disposition(key, kind="SHORT_CIRCUITED", reason="position_already_open",
                                 phase="source_context", event_time=stamp(time + 60), blockingSourceSignalKey=step["blocker"])
        elif kind == "fill":
            lot = receipt.positions[time]
            key = lot.entry_order["sourceSignalKey"]
            order = adapter.orders_by_source[key]
            audit.fill(key, quantity=lot.quantity, price=lot.entry_price, timestamp=lot.entry_time)
            order["historicalExecution"] = {"state": "FILLED", "quantity": lot.quantity,
                                            "timestamp": lot.entry_time.isoformat(), "price": lot.entry_price}
            recorder.pending(key, state="FILLED", pending_kind="entry", event_time=lot.entry_time.isoformat(),
                             quantity=lot.quantity, submission_sequence=audit.pending_sequences.pop(key))
            recorder.fill(order, lot)
        elif kind == "settlement":
            exit = receipt.exits[time]
            recorder.settlement(trades[time], receipt.positions[exit["entryTime"]], balance=exit["cash"])
        else:
            raise ValueError(f"unrecognized native account step: {kind}")
    if (recorder._sequence > receipt.account["finalSequence"] or audit.pending_sequences
            or receipt.account["advanceCount"] != 2 * receipt.bars):
        raise ValueError("incomplete native account receipt")
    recorder._advance_count = receipt.account["advanceCount"]
    recorder.finish()
    recorder.output["coverage"].update(advanceDigest=receipt.account["advanceDigest"],
                                         sourcePopulation="ENTRY_CANDIDATES_ONLY", nonEntrySourceCount=audit.non_entries)
    audit.bars = audit.account_checks = receipt.bars
    audit.last_clock, audit.last_close = stamp(receipt.last_time), stamp(receipt.last_time + 60)
    audit.exit_checks = trace.counts["EE_DECISION"]
    rows = list(trades.values())
    proof = audit.seal(expected_bars=receipt.bars, trades=rows, orders=adapter.orders)
    equity, contract = receipt.data_days(adapter.state.request).finalize()
    signal_metrics = owner._signal_metrics([{"action": row["side"]} for row in audit.entries.values()],
                                          request, workflow, signal_count=audit.sources)
    signal_metrics.update(replaySources=["shared_historical_workflow_replay"], countBasis="complete_source_occurrences")
    trade_metrics = owner._trade_metrics(rows, request)
    trade_metrics.update(maxDrawdownPct=receipt.execution["maxDrawdownPct"],
                         drawdownBasis="SHARED_REPLAY_INTRADAY_EQUITY_PEAK_FRACTION")
    result = _ExperimentResult(
        experiment_id="baseline", label="Baseline", kind="baseline", workflow=workflow,
        signals=[], signal_metrics=signal_metrics, risk_events=[], risk_metrics=adapter.risk_metrics(),
        exit_events=[], exit_metrics={"exitEvents": audit.exit_checks, "countBasis": "native_held_position_checks"},
        order_events=adapter.orders, order_metrics=adapter.order_metrics(), trade_events=rows, trade_metrics=trade_metrics,
        session_evidence={"executionTrace": trace.snapshot(), "curves": {"dataDayEquity": equity},
                          "dataDayEquityContract": contract}, historical_evidence=proof,
        account_rule_evidence=recorder.output,
    )
    data = _ReplayData("MNQ", "1m", range(receipt.bars), [])
    started = perf_counter()
    report = owner._build_report(run_id, request, workflow, ["deployment_readiness"], data, result, [])
    payload = report.model_dump(mode="json", by_alias=True)
    receipt.timing["studioReportBuilder"] = perf_counter() - started
    return payload, rows
