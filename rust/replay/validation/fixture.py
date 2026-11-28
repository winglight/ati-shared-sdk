"""Materialize deterministic synthetic OHLC fixtures for the local replay trial."""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa

START = int(datetime(2025, 1, 2, 14, 30, tzinfo=UTC).timestamp())
STEP = 300
SYMBOL = "MNQ"
TIMEFRAME = "5m"
SCHEMA = pa.schema([
    ("time", pa.int64()),
    ("open", pa.float64()),
    ("high", pa.float64()),
    ("low", pa.float64()),
    ("close", pa.float64()),
    ("volume", pa.float64()),
])


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def rule(field, operator, threshold, *, rule_id, operand_type):
    return {
        "id": rule_id,
        "left": {"type": operand_type, "ref": field},
        "operator": operator,
        "right": {"type": "constant", "value": threshold},
    }


def workflow():
    nodes = [
        ("bars", "source.market_bars", {"symbol": SYMBOL, "timeframe": TIMEFRAME, "lookbackBars": 1}),
        ("features", "feature.indicator_pack", {
            "version": "indicator_pack.v3",
            "computations": [{
                "id": "body",
                "condition": {"type": "always"},
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {
                    "close": {"ref": "bar.close", "type": "series"},
                    "open": {"ref": "bar.open", "type": "series"},
                },
                "outputs": {"value": "body"},
                "parameters": {"expression": "input.close - input.open", "language": "feature_formula.v2"},
            }],
        }),
        ("decision", "decision.signal_rule_engine", {
            "version": "signal_rule_engine.dsl.v1",
            "direction": "long_only",
            "combine": "all",
            "entryRules": [rule("body", "gt", 0.5, rule_id="positive-body", operand_type="feature")],
            "exitRules": [],
        }),
        ("signals", "execution.trade_signal_batch", {}),
    ]
    return {
        "schemaVersion": "strategy-studio-workflow.v3",
        "workflowId": "local-rust-replay-fixture-v1",
        "name": "Synthetic body breakout",
        "executionProfile": {"mode": "backtest", "symbol": SYMBOL, "timeframe": TIMEFRAME, "timezone": "UTC"},
        "workflowConfig": {"evaluationMode": "vectorized", "stateful": False},
        "outputContract": {"type": "trade_signal_batch", "publishable": False},
        "runtimeSpecs": {
            "riskSpec": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
            "eeSpec": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": [{
                "ruleId": "fixed-stop",
                "layer": "risk",
                "semantic": "hard_stop.fixed_points",
                "enabled": True,
                "triggerParams": {"mode": "fixed_points", "value": 2.0},
            }, {
                "ruleId": "holding-cap",
                "layer": "risk",
                "semantic": "time_stop.max_holding",
                "enabled": True,
                "triggerParams": {"maxHoldingBars": 3},
            }]},
        },
        "nodes": [
            {"nodeId": identifier, "title": identifier, "type": kind, "config": config}
            for identifier, kind, config in nodes
        ],
        "edges": [
            {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
            {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
        ],
        "outputNodeId": "signals",
    }


def bars(first, size, count, *, no_signals, terminal_entry):
    columns = [[] for _ in SCHEMA]
    for index in range(first, first + size):
        cycle, slot = divmod(index, 64)
        base = 16000.0 + (cycle % 63) * 0.25
        entry = slot in {0, 1, 8, 16} or (not terminal_entry and index == count - 2)
        if index == count - 1:
            entry = terminal_entry
        close = base + 1.0 if entry and not no_signals else base
        if cycle % 3 == 0 and slot == 3:
            low = base - 4.0
        else:
            low = base - 0.25
        values = [START + STEP * index, base, max(base, close) + 0.25, low, close, 100.0]
        for column, value in zip(columns, values, strict=True):
            column.append(value)
    return pa.RecordBatch.from_arrays(
        [pa.array(column, type=field.type) for column, field in zip(columns, SCHEMA, strict=True)],
        schema=SCHEMA,
    )


def create(output, count, batch_size, *, no_signals=False, terminal_entry=False):
    if count <= 0 or not 1 <= batch_size <= 8192:
        raise ValueError("expected positive row count and 1–8192 rows per batch")
    output.mkdir(parents=True, exist_ok=False)
    source = output / "bars.arrow"
    with pa.OSFile(str(source), "wb") as stream, pa.ipc.new_stream(stream, SCHEMA) as writer:
        for first in range(0, count, batch_size):
            writer.write_batch(bars(first, min(batch_size, count - first), count,
                                    no_signals=no_signals, terminal_entry=terminal_entry))
    execution = {
        "initialCash": 1_000_000.0,
        "defaultQuantity": 1,
        "commissionModel": "fixed:0.625",
        "slippageModel": {"type": "fixed_ticks", "ticks": 1.0, "tickSize": 0.25},
        "flattenAtEnd": True,
    }
    manifest = {
        "schema": "ati-replay-fixture.v1",
        "source": "SYNTHETIC_TEST_ONLY",
        "barsSha256": sha256(source),
        "rowCount": count,
        "batchSize": batch_size,
        "start": START,
        "endExclusive": START + count * STEP,
        "barSeconds": STEP,
        "workflow": workflow(),
        "requests": {
            "backtest": {**execution, "fillModel": {"type": "next_bar_open"}},
            "simulation": {**execution, "fillModel": "bar_close", "commissionMultiplier": 2.0},
        },
    }
    with (output / "manifest.json").open("x") as stream:
        json.dump(manifest, stream, sort_keys=True, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rows", required=True, type=int)
    parser.add_argument("--batch-size", required=True, type=int)
    parser.add_argument("--no-signals", action="store_true")
    parser.add_argument("--terminal-entry", action="store_true")
    args = parser.parse_args()
    create(args.output, args.rows, args.batch_size, no_signals=args.no_signals,
           terminal_entry=args.terminal_entry)


if __name__ == "__main__":
    main()
