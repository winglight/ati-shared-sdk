import copy
from decimal import Decimal
import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).parents[1] / 'src/ati_shared_sdk/common/strategy_semantics/liquidity_pool_reducer.py'
spec = importlib.util.spec_from_file_location('recovered_pool', path)
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)


def event(level=101, origin=0, side=1, source=2):
    return dict(level=level, originBarIndex=origin, side=side, sourceClass=source, kind='test')


def row(events=None, **kwargs):
    result = dict(high=100, low=99, close=100, atr=1, levelEvents=events or [])
    result.update(kwargs)
    return result


class ReducerTests(unittest.TestCase):
    def setUp(self):
        self.config = pool.compile_liquidity_level_config({})

    def step(self, state, bar, index=0, **config):
        return pool.step_liquidity_state(state, bar, {**self.config, **config}, index)

    def test_empty_state_and_no_owner_state(self):
        state, output = self.step(pool.initialize_liquidity_state(), row())
        self.assertEqual(state, {'levels': [], 'nextOrdinal': 0})
        self.assertEqual(set(output), set(pool.OUTPUTS))
        self.assertEqual(output['liquidityUpSource'], -1)

    def test_numeric_compatible(self):
        for make in (str, Decimal, float):
            with self.subTest(make=make):
                state, _ = self.step(pool.initialize_liquidity_state(), row([event(make(101))], high=make(100), low=make(99), close=make(100), atr=make(1)))
                state['levels'][0]['level'] = make(101)
                _, out = self.step(state, row(high=make(102), low=make(99), close=make(100), atr=make(1)), 1)
                self.assertEqual(out['liquidityDownSource'], 2)

    def test_invalid_numerics_do_not_mutate(self):
        bad_values = (True, False, float('nan'), float('inf'), '-Infinity', 'NaN', '1e9999', 'bad', Decimal('NaN'))
        for field in ('high', 'atr', 'event'):
            for bad in bad_values:
                with self.subTest(field=field, bad=str(bad)):
                    state = pool.initialize_liquidity_state()
                    before = copy.deepcopy(state)
                    bar = row([event(bad)]) if field == 'event' else row(**{field: bad})
                    with self.assertRaises(ValueError):
                        self.step(state, bar)
                    self.assertEqual(state, before)

    def test_raw_null_atr_and_cross_before_expiry(self):
        state, _ = self.step(pool.initialize_liquidity_state(), row([event()]))
        state, out = self.step(state, row(high=102, close=100, atr=None), 501)
        self.assertTrue(out['liquidityRawBuySideSweep'])
        self.assertEqual(out['liquidityDownSource'], -1)
        self.assertEqual(state['levels'], [])

    def test_cross_consumes_without_reclaim(self):
        state, out = self.step(pool.initialize_liquidity_state(), row([event()], high=102, close=102))
        self.assertEqual(state['levels'], [])
        self.assertFalse(out['liquidityRawBuySideSweep'])

    def test_touch_is_not_cross(self):
        state, out = self.step(pool.initialize_liquidity_state(), row([event()], high=101))
        self.assertEqual(len(state['levels']), 1)
        self.assertFalse(out['liquidityRawBuySideSweep'])

    def test_merge_oldest_preserves_origin_and_ordinal(self):
        state, _ = self.step(pool.initialize_liquidity_state(), row([event(101, source=0), event(101.05, source=0)]))
        self.assertEqual(state['nextOrdinal'], 1)
        self.assertEqual(state['levels'][0], dict(level=101.05, originBarIndex=0, side=1, sourceClass=1, kind='EQH', ordinal=0))

    def test_cap_evicts_oldest_same_side(self):
        state, _ = self.step(pool.initialize_liquidity_state(), row([event(101), event(102), event(98, side=-1)]), capacityPerSide=1)
        self.assertEqual([x['level'] for x in state['levels']], [102, 98])

    def test_priority_and_equal_rank_newest(self):
        state, out = self.step(pool.initialize_liquidity_state(), row([event(101), event(101.5), event(101.75, source=3)], high=102))
        self.assertEqual(out['liquidityDownSource'], 3)
        self.assertEqual(out['liquidityValue']['downOrder'], 2)
        _, out = self.step(pool.initialize_liquidity_state(), row([event(101), event(101.5)], high=102))
        self.assertEqual(out['liquidityValue']['downOrder'], 1)

    def test_masks_and_depth(self):
        _, out = self.step(pool.initialize_liquidity_state(), row([event(101, source=0)], high=102), minimumSweepDepthAtr=2)
        self.assertTrue(out['liquidityRawBuySideSweep'])
        self.assertEqual(out['liquidityDownSource'], -1)
        _, out = self.step(pool.initialize_liquidity_state(), row([event(101, source=0)], high=102))
        self.assertEqual(out['liquidityDownSource'], 0)
        self.assertEqual(out['liquidityReversalDownSource'], -1)

    def test_null_event_validates_shape(self):
        state, _ = self.step(pool.initialize_liquidity_state(), row([event(None)]))
        self.assertEqual(state['nextOrdinal'], 0)
        malformed = event(None); malformed['originBarIndex'] = 1
        with self.assertRaises(ValueError):
            self.step(state, row([malformed]))

    def test_restored_corruption(self):
        state, _ = self.step(pool.initialize_liquidity_state(), row([event()]))
        mutations = [lambda s: s.update(cursor=0), lambda s: s.update(nextOrdinal=0),
                     lambda s: s['levels'][0].update(originBarIndex=2),
                     lambda s: s['levels'][0].update(extra=1),
                     lambda s: s['levels'][0].update(side=True),
                     lambda s: s['levels'].append(copy.deepcopy(s['levels'][0]))]
        for mutate in mutations:
            bad = copy.deepcopy(state); mutate(bad)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                self.step(bad, row(), 1)

    def test_config_boundaries_and_no_extra_fields(self):
        for config in ({'unknown': 1}, {'version': 'wrong'}, {'capacityPerSide': 0},
                       {'maxAgeBars': 1000001}, {'maxEventsPerBar': 1025},
                       {'sourcePriority': [0, 0]}, {'eventsField': '  '},
                       {'mergeKindBySide': {'1': 'H'}}, {'minimumSweepDepthAtr': -1}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                pool.compile_liquidity_level_config(config)
        valid = pool.compile_liquidity_level_config({'mergeKindBySide': {'1': '', '-1': ''}})
        self.assertEqual(valid['mergeKindBySide']['1'], '')

    def test_custom_priority_and_sell_side(self):
        _, out = self.step(pool.initialize_liquidity_state(), row([event(98, side=-1, source=2), event(97, side=-1, source=3)], low=96), sourcePriority=[3, 2, 1, 0])
        self.assertTrue(out['liquidityRawSellSideSweep'])
        self.assertEqual(out['liquidityUpSource'], 2)
        self.assertEqual(out['liquidityReversalUpSource'], 2)

    def test_age_boundary_and_future_origin(self):
        state, _ = self.step(pool.initialize_liquidity_state(), row([event()]))
        still, _ = self.step(state, row(), 500)
        self.assertEqual(len(still['levels']), 1)
        gone, _ = self.step(state, row(), 501)
        self.assertEqual(gone['levels'], [])
        with self.assertRaises(ValueError):
            self.step(pool.initialize_liquidity_state(), row([event(origin=1)]))
        with self.assertRaises(ValueError):
            self.step(pool.initialize_liquidity_state(), row(), 2**53)

    def test_required_columns_cannot_default_to_empty(self):
        for field in ('atr', 'levelEvents'):
            bar = row(); del bar[field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'column missing'):
                self.step(pool.initialize_liquidity_state(), bar)

    def test_configuration_numbers_are_not_row_numeric_strings(self):
        for field in ('equalityAtrMultiplier', 'minimumSweepDepthAtr'):
            for value in ('0.1', Decimal('0.1'), True):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    pool.compile_liquidity_level_config({field: value})

    def test_determinism_state_roundtrip(self):
        import json
        state = pool.initialize_liquidity_state()
        restored = pool.initialize_liquidity_state()
        for index in range(600):
            bar = row([event(101 + index % 5, origin=index)] if index % 7 == 0 else [], high=106 if index % 31 == 0 else 100)
            state, expected = self.step(state, bar, index)
            restored, actual = self.step(json.loads(json.dumps(restored)), bar, index)
            self.assertEqual((state, expected), (restored, actual))


if __name__ == '__main__':
    unittest.main()
