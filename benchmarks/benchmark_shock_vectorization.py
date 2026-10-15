"""Run from SDK root with PYTHONPATH=src; no network or production access.

Run --mode scalar before and after a change to inspect repeatability. The
baseline switch only disables the optimization helper in this process.
"""
import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import platform
from pathlib import Path
import statistics
import time
import sys

sys.path.insert(0, str(Path(__file__).parent))
from shock_fixture import bars, workflow_payload
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
import ati_shared_sdk.common.workflow_runtime.computation_executor as executor_module
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def checksum(value):
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(sort_keys=True, separators=(',', ':'), allow_nan=False)
    for token in encoder.iterencode(value):
        digest.update(token.encode())
    return digest.hexdigest()


@contextmanager
def scalar_mode(enabled):
    name = 'try_evaluate_formula_vectorized'
    original = getattr(executor_module, name, None)
    if enabled and original is not None:
        setattr(executor_module, name, lambda *a, **kw: None)
    try:
        yield
    finally:
        if original is not None:
            setattr(executor_module, name, original)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sizes', nargs='+', type=int, default=[25000, 100000])
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--mode', choices=['scalar', 'vector'], default='vector')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    payload = workflow_payload()
    config = next(node['config'] for node in payload['nodes'] if node['nodeId'] == 'features')
    plan = ComputationCompiler().compile(config)
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
    results = {'mode': args.mode, 'synthetic': True, 'profiling': False,
               'python': platform.python_version(), 'sizes': []}
    variables = {'symbol': 'SPY', 'timeframe': '1m', 'runtimeMode': 'backtest'}
    with scalar_mode(args.mode == 'scalar'):
        for count in args.sizes:
            rows = bars(count)
            entry = {'bars': count}
            for stage in ['features', 'workflow']:
                elapsed = []
                digests = []
                for repeat in range(args.repeats):
                    start = time.perf_counter()
                    if stage == 'features':
                        result = ComputationExecutor().execute(plan, rows, variables=variables, node_config=config)
                        data = result.feature_rows
                    else:
                        result = asyncio.run(StrategyStudioWorkflowEngine().run(
                            workflow, inputs={'bars': rows, 'symbol': 'SPY', 'timeframe': '1m'},
                            variables=variables, trusted_internal_replay=True, compact_internal_replay=True))
                        assert result.status == 'completed', result.error
                        data = result.output
                    elapsed.append(time.perf_counter() - start)
                    digests.append(checksum(data))
                    if stage == 'workflow':
                        entry['signals'] = len(data['data']['signals'])
                    print(args.mode, count, stage, repeat, elapsed[-1], digests[-1], flush=True)
                assert len(set(digests)) == 1, 'nondeterministic output'
                median = statistics.median(elapsed)
                entry[stage] = {'seconds': elapsed, 'median_seconds': median,
                                'bars_per_second': count / median, 'output_sha256': digests[0]}
            results['sizes'].append(entry)
            args.output.write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
