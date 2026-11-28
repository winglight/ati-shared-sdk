"""Check BBE75 Rust numeric output against the SDK's registered indicators."""

import argparse
import json
from pathlib import Path

from ati_shared_sdk.common.strategy_semantics.indicators import ema_series, macd_series, rsi_series

from studio import Corpus


def run(corpus, trace):
    signal_bars = corpus.sources["source_signal"]
    signal_close = [row["close"] for row in signal_bars]
    macd, signal, _ = macd_series(signal_close, 12, 26, 9)
    rsi = rsi_series(signal_close, 14)
    expected = {"5m": [], "15m": []}
    previous = None
    for bar, line, baseline, relative in zip(signal_bars, macd, signal, rsi, strict=True):
        cross_long = previous is not None and line > baseline and previous[0] <= previous[1]
        cross_short = previous is not None and line < baseline and previous[0] >= previous[1]
        expected["5m"].append([int(bar["end"].timestamp()), line, baseline, relative, cross_long, cross_short])
        previous = (line, baseline)
    limit = signal_bars[-1]["end"]
    trend_bars = [row for row in corpus.sources["source_trend"] if row["end"] <= limit]
    for bar, average in zip(trend_bars, ema_series([row["close"] for row in trend_bars], 200), strict=True):
        expected["15m"].append([int(bar["end"].timestamp()), average,
                                bar["close"] > average, bar["close"] < average])
    count = {"5m": 0, "15m": 0}
    with trace.open() as stream:
        for data in map(json.loads, stream):
            timeframe, *actual = data
            slot = count[timeframe]
            values = expected[timeframe][slot]
            if len(actual) < len(values) or actual[:len(values)] != values:
                raise ValueError(f"{timeframe}[{slot}] expected {values}, found {actual}")
            count[timeframe] += 1
    if count != {key: len(values) for key, values in expected.items()}:
        raise ValueError("missing Rust indicator observations")
    return {"matched": True, "numericFields": ["EMA200", "MACD line/signal", "RSI14"],
            "decisionFields": ["MACD crossing", "trend direction"], "byTimeframe": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(Corpus(args.fixture, smoke=args.smoke), args.trace)))


if __name__ == "__main__":
    main()
