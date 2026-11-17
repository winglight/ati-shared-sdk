"""Real ordered-graph preflight and sparse-score compatibility, synthetic prices."""
import gc
import tracemalloc
from datetime import datetime,timedelta,timezone
import pytest
from test_ordered_mtf_signal_pages import fixture,VARIABLES,OPTIONS
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine,_extract_signal_rows
from ati_shared_sdk.common.strategy_semantics.feature_frame import parse_utc_timestamp


class NoComputation(StrategyStudioWorkflowEngine):
    async def run(self,*args,**kwargs):
        raise AssertionError('Rejected source must never execute a graph')


async def reject_source(rows,primary,code):
    workflow,_,daily=fixture(1)
    owner=FeatureCheckpointReplay(workflow,'synthetic-source')
    before=owner.export_state({})
    with pytest.raises(ValueError,match=code):
        await owner.run_signal_pages(NoComputation(),workflow,
            inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}},variables=VARIABLES,
            primary_bars=primary,source_identity='synthetic-source',page_size=137,
            computation_replay_states={},**OPTIONS)
    assert owner.export_state({})==before


@pytest.mark.asyncio
@pytest.mark.parametrize('clocks',[
    ['2020-01-01T00:00:00Z','2020-01-01T00:00:00+00:00'],
    ['2020-01-01T00:05:00Z','2020-01-01T00:00:00Z'],
    ['2020-01-01T01:00:00+01:00','2020-01-01T00:00:00Z'],
])
async def test_source_duplicates_and_reordering_still_fail_before_any_computation(clocks):
    await reject_source([{'timestamp':clock} for clock in clocks],[], 'ordered_page_source_order_invalid')


@pytest.mark.asyncio
async def test_later_invalid_clock_preserves_original_parse_before_order_error():
    # The original list comprehension parsed every timestamp before checking order.
    rows=[{'timestamp':clock} for clock in ['2020-01-01T00:05:00Z','2020-01-01T00:00:00Z','not-a-timestamp']]
    with pytest.raises(ValueError) as expected:
        parse_utc_timestamp('not-a-timestamp',path='source.timestamp')
    await reject_source(rows,[],__import__('re').escape(str(expected.value)))


@pytest.mark.asyncio
async def test_source_preflight_peak_does_not_grow_with_unrequested_history():
    start=datetime(2019,5,6,tzinfo=timezone.utc)
    peaks=[]
    for count in (4096,65536):
        rows=[{'timestamp':(start+timedelta(minutes=5*i)).isoformat()} for i in range(count)]
        # A real but absent score timestamp exercises the source-membership scan.
        primary=[{'timestamp':(start+timedelta(minutes=5*count)).isoformat()}]
        workflow,_,daily=fixture(1)
        owner=FeatureCheckpointReplay(workflow,'synthetic-source');engine=NoComputation()
        inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
        gc.collect();tracemalloc.start()
        try:
            with pytest.raises(ValueError,match='ordered_page_primary_mismatch'):
                await owner.run_signal_pages(engine,workflow,inputs=inputs,variables=VARIABLES,
                    primary_bars=primary,source_identity='synthetic-source',page_size=137,
                    computation_replay_states={},**OPTIONS)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:tracemalloc.stop()
        assert not owner.checkpoints and owner.last_primary_time is None
    # Fixed graph compilation costs about 1.7 MiB; source history must not add to it.
    assert max(peaks)<4*1024*1024
    assert peaks[1]<peaks[0]+256*1024


@pytest.mark.asyncio
async def test_sparse_score_clocks_keep_exact_full_graph_signals_and_restart_rejection():
    workflow,rows,daily=fixture(500)
    inputs={'bars':{'bars':rows},'daily_bars':{'bars':daily}}
    full=await StrategyStudioWorkflowEngine().run(workflow,inputs=inputs,variables=VARIABLES,trusted_internal_replay=True)
    assert full.status=='completed',full.error
    primary=rows[::3]+rows[-1:]
    wanted={parse_utc_timestamp(r['timestamp'],path='score') for r in primary}
    expected=[row for row in _extract_signal_rows(full.output) if parse_utc_timestamp(row['timestamp'],path='signal') in wanted]
    owner=FeatureCheckpointReplay(workflow,'synthetic-source');states={}
    actual=await owner.run_signal_pages(StrategyStudioWorkflowEngine(),workflow,inputs=inputs,
        variables=VARIABLES,primary_bars=primary,source_identity='synthetic-source',page_size=137,
        computation_replay_states=states,**OPTIONS)
    assert actual.status=='completed',actual.error
    assert _extract_signal_rows(actual.output)==expected
    before=owner.export_state(states)
    with pytest.raises(ValueError,match='simulation_feature_checkpoint_page_order_invalid'):
        await owner.run_signal_pages(StrategyStudioWorkflowEngine(),workflow,inputs=inputs,
            variables=VARIABLES,primary_bars=primary,source_identity='synthetic-source',page_size=137,
            computation_replay_states=states,**OPTIONS)
    assert owner.export_state(states)==before


class PageBoundary(RuntimeError):
    pass


class StopAtPage(StrategyStudioWorkflowEngine):
    async def run(self, *args, **kwargs):
        raise PageBoundary('synthetic_preflight_complete')


@pytest.mark.asyncio
async def test_full_scoring_window_preflight_has_bounded_auxiliary_memory():
    start = datetime(2019, 5, 6, tzinfo=timezone.utc)
    peaks = []
    for count in (4096, 65536):
        rows = [{'timestamp': (start + timedelta(minutes=5*i)).isoformat()} for i in range(count)]
        workflow, _, daily = fixture(1)
        owner = FeatureCheckpointReplay(workflow, 'synthetic-full-score')
        before = owner.export_state({})
        gc.collect(); tracemalloc.start()
        try:
            with pytest.raises(PageBoundary, match='synthetic_preflight_complete'):
                await owner.run_signal_pages(StopAtPage(), workflow,
                    inputs={'bars': {'bars': rows}, 'daily_bars': {'bars': daily}}, variables=VARIABLES,
                    primary_bars=rows, source_identity='synthetic-full-score', page_size=137,
                    computation_replay_states={}, **OPTIONS)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
        assert owner.export_state({}) == before
    assert max(peaks) < 4 * 1024 * 1024, peaks
    assert peaks[1] < peaks[0] + 256 * 1024, peaks


@pytest.mark.asyncio
@pytest.mark.parametrize('selection', ['tuple', 'generator', 'utc_alias'])
async def test_score_clock_lookup_preserves_sparse_iterables_and_utc_aliases(selection):
    workflow, rows, daily = fixture(500)
    inputs = {'bars': {'bars': rows}, 'daily_bars': {'bars': daily}}
    full = await StrategyStudioWorkflowEngine().run(workflow, inputs=inputs, variables=VARIABLES,
        trusted_internal_replay=True)
    assert full.status == 'completed', full.error
    chosen = rows[::3]
    expected = {parse_utc_timestamp(row['timestamp'], path='score') for row in chosen}
    wanted = [r for r in _extract_signal_rows(full.output)
              if parse_utc_timestamp(r['timestamp'], path='signal') in expected]
    if selection == 'tuple':
        chosen = tuple(chosen)
    elif selection == 'generator':
        chosen = (row for row in chosen)
    else:
        chosen = [{**row, 'timestamp': row['timestamp'].replace('+00:00', 'Z')} for row in chosen]
    owner = FeatureCheckpointReplay(workflow, 'synthetic-source')
    result = await owner.run_signal_pages(StrategyStudioWorkflowEngine(), workflow,
        inputs=inputs, variables=VARIABLES, primary_bars=chosen, source_identity='synthetic-source',
        page_size=137, computation_replay_states={}, **OPTIONS)
    assert result.status == 'completed', result.error
    assert _extract_signal_rows(result.output) == wanted


@pytest.mark.asyncio
@pytest.mark.parametrize('indices', [[1, 0], [0, 0]])
async def test_reordered_or_duplicate_scoring_clocks_fail_before_computation(indices):
    workflow, rows, daily = fixture(3)
    owner = FeatureCheckpointReplay(workflow, 'synthetic-source')
    before = owner.export_state({})
    with pytest.raises(ValueError, match='ordered_page_primary_order_invalid'):
        await owner.run_signal_pages(NoComputation(), workflow,
            inputs={'bars': {'bars': rows}, 'daily_bars': {'bars': daily}}, variables=VARIABLES,
            primary_bars=[rows[i] for i in indices], source_identity='synthetic-source',
            page_size=137, computation_replay_states={}, **OPTIONS)
    assert owner.export_state({}) == before


@pytest.mark.asyncio
async def test_later_bad_score_clock_still_precedes_score_order_rejection():
    workflow, rows, daily = fixture(3)
    owner = FeatureCheckpointReplay(workflow, 'synthetic-source')
    before = owner.export_state({})
    with pytest.raises(ValueError) as expected:
        parse_utc_timestamp('not-a-timestamp', path='source.timestamp')
    with pytest.raises(ValueError, match=__import__('re').escape(str(expected.value))):
        await owner.run_signal_pages(NoComputation(), workflow,
            inputs={'bars': {'bars': rows}, 'daily_bars': {'bars': daily}}, variables=VARIABLES,
            primary_bars=[rows[1], rows[0], {'timestamp': 'not-a-timestamp'}],
            source_identity='synthetic-source', page_size=137,
            computation_replay_states={}, **OPTIONS)
    assert owner.export_state({}) == before
