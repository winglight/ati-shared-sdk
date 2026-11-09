"""Isolated synthetic feature replay; never starts or resumes a research run.

Run each mode in a fresh process to compare Linux ru_maxrss (KiB). The optional
workflow file stays local. No strategy definitions or row values are printed.
"""
from __future__ import annotations
import argparse
import asyncio
import json
import math
import resource
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
    FeatureCheckpointReplay, supports_bounded_feature_graph_replay,
)


def rows(start, stop, symbol, timeframe, minutes):
    origin = datetime(2020, 1, 2, 14, 30, tzinfo=UTC)
    return [dict(timestamp=(origin+timedelta(minutes=i*minutes)).isoformat(),
                 end=(origin+timedelta(minutes=(i+1)*minutes)).isoformat(),
                 symbol=symbol, timeframe=timeframe, open=100+math.sin(i/7),
                 high=102+math.sin(i/7), low=98+math.sin(i/7),
                 close=100+math.sin(i/9), volume=100+i%20)
            for i in range(start, stop)]


def peak_kib():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak/1024 if sys.platform == 'darwin' else peak)


async def main(args):
    workflow = StrategyStudioWorkflowDefinition.model_validate_json(args.workflow.read_text())
    if not supports_bounded_feature_graph_replay(workflow):
        raise ValueError('workflow_not_supported_by_bounded_feature_graph')
    source = next(n for n in workflow.nodes if n.type in {'source.market_bars','input.market_bars'})
    symbol, timeframe = workflow.execution_profile.symbol, workflow.execution_profile.timeframe
    minutes = {'1m':1,'5m':5,'15m':15,'30m':30,'1h':60,'4h':240}[timeframe]
    engine = StrategyStudioWorkflowEngine()
    checkpoint = FeatureCheckpointReplay(workflow, {'fixture':'synthetic-memory'})
    states = {}
    variables = dict(symbol=symbol,timeframe=timeframe,timezone='America/New_York',
                     runtimeMode='backtest',__replayIntervalSeconds__=minutes*60)
    size = args.bars if args.mode in {'full','warmup'} else args.page_size
    peaks = []
    started = time.perf_counter()
    for start in range(0,args.bars,size):
        bars = rows(start,min(start+size,args.bars),symbol,timeframe,minutes)
        inputs = {'bars':bars,source.node_id:{'bars':bars}}
        options = dict(inputs=inputs,variables=variables,validate_workflow=False,
                       trusted_internal_replay=True,compact_internal_replay=True,emit_events=False)
        if args.mode == 'full':
            result = await engine.run(workflow,**options)
        else:
            replay = checkpoint.run_signal_pages if args.mode == 'warmup' else checkpoint.run
            primary = bars[-args.page_size:] if args.mode == 'warmup' else bars
            result = await replay(engine,workflow,primary_bars=primary,
                **({'page_size':args.page_size} if args.mode == 'warmup' else {}),
                source_identity=checkpoint.source_identity,computation_replay_states=states,**options)
        if result.status != 'completed':
            raise RuntimeError('synthetic_feature_replay_failed')
        del result,bars,inputs,options
        peaks.append(peak_kib())
    print(json.dumps(dict(mode=args.mode,bars=args.bars,pageSize=args.page_size if args.mode=='warmup' else size,peakRssKiB=max(peaks),
        firstPagePeakKiB=peaks[0],lastPagePeakKiB=peaks[-1],
        checkpointBytes=len(json.dumps(checkpoint.export_state(states))) if states else None,
        seconds=round(time.perf_counter()-started,3))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workflow',type=Path,default=Path(__file__).resolve().parents[2]/'tests/fixtures/bounded_merged_features.json')
    parser.add_argument('--mode',choices=['full','paged','warmup'],default='paged')
    parser.add_argument('--bars',type=int,default=131072)
    parser.add_argument('--page-size',type=int,default=4096)
    args = parser.parse_args()
    if args.bars < 1 or args.page_size < 1:parser.error('bars and page-size must be positive')
    asyncio.run(main(args))
